"""Restricted Programmatic Tool Calling (PTC) executor for Atlas.

A model-authored program runs inside one ``async def`` wrapper with no imports,
no dunder attribute access, and a strict AST node allowlist. Every tool call is
still routed through the caller-supplied ``call_tool`` callback, so the real
registry, permission and approval policy remain authoritative; this module only
adds batching, filtering/aggregation and hard resource ceilings.

Invariants enforced here:
  * static AST validation before compilation (``validate_program``);
  * safe globals: ``json``/``re``/``math``/``collections`` plus an explicit
    builtin allowlist, a capped ``range`` and the injected loop tick;
  * bounded AST size, loop iterations, tool calls, wall-clock time and output.
"""

from __future__ import annotations

import ast
import asyncio
import builtins
import collections
import inspect
import json
import math
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "PtcError",
    "PtcLimitExceeded",
    "PtcLimits",
    "PtcProgramError",
    "PtcValidationError",
    "execute_program",
    "run_tool_program",
    "validate_program",
]

_PROGRAM_FILENAME = "<atlas-ptc-program>"
_WRAPPER_NAME = "__ptc_program__"
_WRAPPER_SOURCE = f"async def {_WRAPPER_NAME}():\n    pass\n"
_TICK_NAME = "__ptc_tick__"
_MISSING_NAME = "__ptc_missing__"
_RESULT_NAME = "result"
_OUTPUT_KIND = "ptc-output"
_MISSING = object()

_RECURSIVE_TOOL_NAMES = frozenset({
    "run_tool_program",
    "ptc_execute",
    "run_code",
    "execute_code",
})

# Names a program may never reference. ``getattr``/``type``/``object`` are here
# because together they reopen the dunder-attribute escape hatch.
_FORBIDDEN_NAMES = frozenset({
    "eval",
    "exec",
    "compile",
    "open",
    "__import__",
    "getattr",
    "setattr",
    "delattr",
    "globals",
    "locals",
    "vars",
    "type",
    "object",
    "super",
    "breakpoint",
    "input",
    "help",
    "memoryview",
    "ctypes",
    "__builtins__",
    "__loader__",
    "__spec__",
    _TICK_NAME,
    _MISSING_NAME,
})

_FORBIDDEN_NODES: tuple[type[ast.AST], ...] = (
    ast.Import,
    ast.ImportFrom,
    ast.ClassDef,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.Lambda,
    ast.Global,
    ast.Nonlocal,
    ast.With,
    ast.AsyncWith,
    ast.Yield,
    ast.YieldFrom,
    ast.Delete,
    ast.Match,
)

_ALLOWED_NODES: frozenset[type[ast.AST]] = frozenset({
    ast.Module,
    ast.Expr,
    ast.Assign,
    ast.AugAssign,
    ast.AnnAssign,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.If,
    ast.Break,
    ast.Continue,
    ast.Pass,
    ast.Raise,
    ast.Assert,
    ast.BoolOp,
    ast.NamedExpr,
    ast.BinOp,
    ast.UnaryOp,
    ast.IfExp,
    ast.Dict,
    ast.Set,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
    ast.Await,
    ast.Compare,
    ast.Call,
    ast.FormattedValue,
    ast.JoinedStr,
    ast.Constant,
    ast.Attribute,
    ast.Subscript,
    ast.Starred,
    ast.Name,
    ast.List,
    ast.Tuple,
    ast.Slice,
    ast.keyword,
    ast.comprehension,
    ast.Load,
    ast.Store,
    ast.Del,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.MatMult,
    ast.Div,
    ast.Mod,
    ast.Pow,
    ast.LShift,
    ast.RShift,
    ast.BitOr,
    ast.BitXor,
    ast.BitAnd,
    ast.FloorDiv,
    ast.Invert,
    ast.Not,
    ast.UAdd,
    ast.USub,
    ast.And,
    ast.Or,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.Is,
    ast.IsNot,
    ast.In,
    ast.NotIn,
})

# Non-dunder attributes that expose frames, module tables or process APIs.
# Dunder attributes are rejected separately by prefix.
_FORBIDDEN_ATTRIBUTES = frozenset({
    "f_back",
    "f_builtins",
    "f_code",
    "f_globals",
    "f_locals",
    "f_trace",
    "gi_code",
    "gi_frame",
    "gi_yieldfrom",
    "cr_code",
    "cr_frame",
    "cr_await",
    "ag_code",
    "ag_frame",
    "tb_frame",
    "tb_next",
    "tb_lasti",
    "tb_lineno",
    "modules",
    "sys",
    "builtins",
    "importlib",
    "subprocess",
    "ctypes",
    "os",
    # ``str.format`` resolves field names (including dunder attributes) at
    # runtime, which would bypass the AST attribute check; ``namedtuple``
    # builds a class dynamically, which would bypass the ClassDef ban.
    "format",
    "format_map",
    "namedtuple",
})

_SAFE_BUILTIN_NAMES = (
    "len",
    "str",
    "int",
    "float",
    "bool",
    "list",
    "dict",
    "set",
    "tuple",
    "sorted",
    "sum",
    "min",
    "max",
    "abs",
    "round",
    "enumerate",
    "zip",
    "isinstance",
    "any",
    "all",
    "repr",
    "Exception",
    "ValueError",
    "KeyError",
    "TypeError",
)

# Built-in exceptions a program (or a tool callback) may plausibly raise. They
# are mapped to PtcProgramError so callers only handle the PtcError hierarchy.
_PROGRAM_EXCEPTION_TYPES: tuple[type[BaseException], ...] = (
    ArithmeticError,
    AssertionError,
    AttributeError,
    LookupError,
    NameError,
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
    MemoryError,
    StopIteration,
    UnicodeError,
)


class PtcError(Exception):
    """Base class for PTC failures; ``code`` is the stable machine-readable tag."""

    default_code = "ptc_error"

    def __init__(self, detail: str = "", *, code: str | None = None) -> None:
        super().__init__(detail)
        self.code = code if code is not None else self.default_code
        self.detail = detail


class PtcValidationError(PtcError):
    """The program, a tool name, or tool arguments violate the PTC contract."""

    default_code = "validation_error"


class PtcLimitExceeded(PtcError):  # noqa: N818 - public API name is fixed by W9-4
    """A configured resource ceiling (or a cancellation) stopped the program."""

    default_code = "limit_exceeded"


class PtcProgramError(PtcError):
    """The validated program failed while running."""

    default_code = "program_error"


@dataclass(frozen=True)
class PtcLimits:
    """Hard ceilings for a single PTC program run."""

    max_ast_nodes: int = 4000
    max_tool_calls: int = 20
    max_loop_iterations: int = 2000
    timeout_seconds: float = 30.0
    max_output_bytes: int = 65536
    #: Windows Job Object per-process memory ceiling for the child.
    max_memory_bytes: int = 512 * 1024 * 1024


def validate_program(source: str, limits: PtcLimits | None = None) -> ast.Module:
    """Parse ``source`` and enforce the static PTC allowlist.

    Returns the validated module so callers can inspect or instrument it. All
    rejections raise :class:`PtcValidationError` with a stable ``code``.
    """
    active = limits if limits is not None else PtcLimits()
    if not isinstance(source, str):
        raise PtcValidationError("program source must be a string", code="invalid_source")
    if not source.strip():
        raise PtcValidationError("program source is empty", code="empty_program")
    if "\x00" in source:
        raise PtcValidationError("program source contains a null byte", code="unsafe_string")

    try:
        tree = ast.parse(source, filename=_PROGRAM_FILENAME, mode="exec")
    except (SyntaxError, ValueError) as exc:
        raise PtcValidationError(f"invalid program syntax: {exc}", code="syntax_error") from exc

    if not tree.body:
        raise PtcValidationError("program source is empty", code="empty_program")

    node_count = sum(1 for _ in ast.walk(tree))
    if node_count > active.max_ast_nodes:
        raise PtcValidationError(
            f"program has {node_count} AST nodes; limit is {active.max_ast_nodes}",
            code="node_limit",
        )

    for node in ast.walk(tree):
        if isinstance(node, _FORBIDDEN_NODES):
            raise PtcValidationError(
                f"{type(node).__name__} is not allowed in a PTC program",
                code="forbidden_syntax",
            )
        if type(node) not in _ALLOWED_NODES:
            raise PtcValidationError(
                f"AST node {type(node).__name__} is not allowed in a PTC program",
                code="node_not_allowed",
            )
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("__"):
                raise PtcValidationError(
                    f"dunder attribute access is not allowed: {node.attr}",
                    code="dunder_attribute",
                )
            if node.attr in _FORBIDDEN_ATTRIBUTES:
                raise PtcValidationError(
                    f"attribute access is not allowed: {node.attr}",
                    code="forbidden_attribute",
                )
        if isinstance(node, ast.Name) and node.id in _FORBIDDEN_NAMES:
            raise PtcValidationError(
                f"name is not allowed in a PTC program: {node.id}",
                code="forbidden_name",
            )
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if "__" in node.value or "\x00" in node.value:
                raise PtcValidationError(
                    "string constants must not contain '__' or a null byte",
                    code="unsafe_string",
                )

    return tree


def _instrument_loops(tree: ast.Module) -> None:
    """Insert ``__ptc_tick__()`` as the first statement of every loop body."""
    loops = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While))
    ]
    for node in loops:
        tick = ast.Expr(
            value=ast.Call(
                func=ast.Name(id=_TICK_NAME, ctx=ast.Load()),
                args=[],
                keywords=[],
            )
        )
        ast.copy_location(tick, node)
        node.body.insert(0, tick)


def _wrap_program(body: list[ast.stmt]) -> ast.Module:
    """Build ``async def __ptc_program__():`` around the validated statements.

    The wrapper seeds ``result`` with a private sentinel and returns it, which
    is how a function-local assignment becomes visible to the executor.
    """
    wrapper = ast.parse(_WRAPPER_SOURCE, filename=_PROGRAM_FILENAME, mode="exec")
    function = wrapper.body[0]
    assert isinstance(function, ast.AsyncFunctionDef)
    seed_result = ast.Assign(
        targets=[ast.Name(id=_RESULT_NAME, ctx=ast.Store())],
        value=ast.Name(id=_MISSING_NAME, ctx=ast.Load()),
    )
    return_result = ast.Return(value=ast.Name(id=_RESULT_NAME, ctx=ast.Load()))
    function.body = [seed_result, *(body or [ast.Pass()]), return_result]
    ast.fix_missing_locations(wrapper)
    return wrapper


def _cancel_requested(cancel_event: object | None) -> bool:
    if cancel_event is None:
        return False
    is_set = getattr(cancel_event, "is_set", None)
    if callable(is_set):
        return bool(is_set())
    if callable(cancel_event):
        return bool(cancel_event())
    return False


def _make_capped_range(max_iterations: int) -> Callable[..., range]:
    """Return a ``range`` that refuses any sequence longer than the loop budget."""

    def capped_range(*args: Any) -> range:
        try:
            value = range(*args)
        except (TypeError, ValueError, OverflowError) as exc:
            raise PtcProgramError(
                f"invalid range arguments: {exc}", code="invalid_range"
            ) from exc
        try:
            length = len(value)
        except OverflowError as exc:
            raise PtcLimitExceeded(
                "range length exceeds the loop iteration limit", code="loop_limit"
            ) from exc
        if length > max_iterations:
            raise PtcLimitExceeded(
                f"range length {length} exceeds loop iteration limit {max_iterations}",
                code="loop_limit",
            )
        return value

    return capped_range


def _build_tool_runners(
    callback: Callable[..., Any],
    allowed_tools: frozenset[str] | None,
    limits: PtcLimits,
    state: dict[str, int],
) -> tuple[Callable[..., Any], Callable[..., Any]]:
    """Create the program-facing ``call_tool``/``call_tools`` closures."""

    async def call_tool(name: str, args: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        if not isinstance(name, str) or not name:
            raise PtcValidationError(
                "tool name must be a non-empty string", code="invalid_tool_name"
            )
        if name in _RECURSIVE_TOOL_NAMES:
            raise PtcValidationError(
                f"recursive tool call is not allowed: {name}", code="recursive_tool_call"
            )
        if allowed_tools is not None and name not in allowed_tools:
            raise PtcValidationError(
                f"tool is not allowed in this program: {name}", code="tool_not_allowed"
            )
        if args is None:
            payload: dict[str, Any] = dict(kwargs)
        else:
            if not isinstance(args, dict):
                raise PtcValidationError(
                    "tool arguments must be a dict", code="invalid_arguments"
                )
            payload = dict(args)
            payload.update(kwargs)
        state["tool_calls"] += 1
        if state["tool_calls"] > limits.max_tool_calls:
            raise PtcLimitExceeded(
                f"tool call limit of {limits.max_tool_calls} exceeded",
                code="tool_call_limit",
            )
        outcome = callback(name, payload)
        if inspect.isawaitable(outcome):
            outcome = await outcome
        if isinstance(outcome, dict) and "data" in outcome:
            return outcome["data"]
        return outcome

    async def call_tools(items: Iterable[dict[str, Any]]) -> list[Any]:
        if isinstance(items, (str, bytes, bytearray, dict)):
            raise PtcValidationError(
                "call_tools expects a sequence of tool items", code="invalid_arguments"
            )
        prepared: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                raise PtcValidationError(
                    "each call_tools item must be a dict", code="invalid_arguments"
                )
            name = item.get("tool")
            if not isinstance(name, str) or not name:
                raise PtcValidationError(
                    "each call_tools item needs a 'tool' name", code="invalid_arguments"
                )
            raw_args = item.get("args", {})
            if raw_args is None:
                raw_args = {}
            if not isinstance(raw_args, dict):
                raise PtcValidationError(
                    "tool arguments must be a dict", code="invalid_arguments"
                )
            prepared.append({"tool": name, "args": dict(raw_args)})
        remaining = limits.max_tool_calls - state["tool_calls"]
        if len(prepared) > remaining:
            raise PtcLimitExceeded(
                f"batch of {len(prepared)} tool calls exceeds the remaining "
                f"budget of {remaining}",
                code="tool_call_limit",
            )
        coroutines = (call_tool(item["tool"], item["args"]) for item in prepared)
        return list(await asyncio.gather(*coroutines))

    return call_tool, call_tools


def _build_namespace(
    capped_range: Callable[..., range],
    call_tool: Callable[..., Any],
    call_tools: Callable[..., Any],
    tick: Callable[[], None],
) -> dict[str, Any]:
    safe_builtins: dict[str, Any] = {
        name: getattr(builtins, name) for name in _SAFE_BUILTIN_NAMES
    }
    safe_builtins["range"] = capped_range
    return {
        "__builtins__": safe_builtins,
        "__name__": _WRAPPER_NAME,
        "json": json,
        "re": re,
        "math": math,
        "collections": collections,
        "range": capped_range,
        "call_tool": call_tool,
        "call_tools": call_tools,
        _TICK_NAME: tick,
        _MISSING_NAME: _MISSING,
    }


def _json_default(value: Any) -> Any:
    """Make sets JSON-friendly; everything else degrades to ``str``."""
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=repr)
    return str(value)


def _serialize_result(value: Any) -> str:
    """Serialize a program result without ever letting odd values escape."""
    try:
        return json.dumps(value, ensure_ascii=False, default=_json_default)
    except (TypeError, ValueError, OverflowError, RecursionError):
        try:
            return json.dumps(repr(value), ensure_ascii=False)
        except (TypeError, ValueError, OverflowError, RecursionError):
            return '"<unserializable>"'


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Trim ``text`` to at most ``max_bytes`` UTF-8 bytes without splitting a code point."""
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


async def _execute_in_child(
    source: str,
    *,
    call_tool: Callable[..., Any],
    allowed_tools: Iterable[str] | None = None,
    limits: PtcLimits | None = None,
    cancel_event: object | None = None,
) -> dict[str, Any]:
    """Execute one program inside the child process and return its raw value.

    This function is only imported by :mod:`atlas.engine.tools.ptc_child`; the
    FastAPI process never runs user code through it. ``call_tool`` is the
    child's RPC bridge, so every call still waits for the parent's authorized
    dispatch result.
    """
    active = limits if limits is not None else PtcLimits()
    tree = validate_program(source, active)

    if _cancel_requested(cancel_event):
        raise PtcLimitExceeded("program cancelled before start", code="cancelled")

    state: dict[str, int] = {"tool_calls": 0, "loop_iterations": 0}
    allowed = None if allowed_tools is None else frozenset(allowed_tools)
    call_tool_runner, call_tools_runner = _build_tool_runners(
        call_tool, allowed, active, state
    )

    def tick() -> None:
        if _cancel_requested(cancel_event):
            raise PtcLimitExceeded("program cancelled", code="cancelled")
        state["loop_iterations"] += 1
        if state["loop_iterations"] > active.max_loop_iterations:
            raise PtcLimitExceeded(
                f"loop iteration limit of {active.max_loop_iterations} exceeded",
                code="loop_limit",
            )

    capped_range = _make_capped_range(active.max_loop_iterations)
    _instrument_loops(tree)
    wrapper = _wrap_program(tree.body)
    namespace = _build_namespace(
        capped_range, call_tool_runner, call_tools_runner, tick
    )
    code = compile(wrapper, _PROGRAM_FILENAME, "exec")
    exec(code, namespace, namespace)
    program = namespace[_WRAPPER_NAME]

    async def run() -> Any:
        try:
            return await program()
        except PtcError:
            raise
        except _PROGRAM_EXCEPTION_TYPES as exc:
            raise PtcProgramError(
                f"program raised {type(exc).__name__}: {exc}", code="program_error"
            ) from exc

    try:
        value = await asyncio.wait_for(run(), timeout=active.timeout_seconds)
    except TimeoutError as exc:
        raise PtcLimitExceeded(
            f"program timed out after {active.timeout_seconds:g}s", code="timeout"
        ) from exc
    if value is _MISSING:
        value = None
    return {
        "result": value,
        "tool_calls": state["tool_calls"],
        "loop_iterations": state["loop_iterations"],
    }


def _child_root() -> Path:
    """The directory that makes ``import atlas`` work in the isolated child."""
    return Path(__file__).resolve().parents[3]


def _child_bootstrap() -> str:
    return (
        "import sys; "
        f"sys.path.insert(0, {str(_child_root())!r}); "
        "from atlas.engine.tools import ptc_child; "
        "raise SystemExit(ptc_child.main())"
    )


def _child_env() -> dict[str, str]:
    """A minimal environment with credential-looking variables removed."""
    markers = ("API_KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "PASSWD")
    env = {
        key: value for key, value in os.environ.items()
        if not any(marker in key.upper() for marker in markers)
    }
    env.update({
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


def _kill_process_tree(process: Any, job: Any = None) -> None:
    """Kill the child and every descendant; never raises, never orphans."""
    if job is not None:
        try:
            job.terminate()
        except (OSError, RuntimeError, AttributeError):
            pass
        try:
            job.close()
        except (OSError, RuntimeError, AttributeError):
            pass
    if process is None:
        return
    children: list[Any] = []
    try:
        import psutil

        parent = psutil.Process(process.pid)
        children = parent.children(recursive=True)
    except ImportError:
        children = []
    except (psutil.Error, OSError):
        children = []
    try:
        process.kill()
    except OSError:
        pass
    for child in reversed(children):
        try:
            child.kill()
        except (psutil.Error, OSError):
            pass
    try:
        process.wait(timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        pass
    if children:
        try:
            import psutil

            psutil.wait_procs(children, timeout=3)
        except ImportError:
            pass
        except (psutil.Error, OSError):
            pass
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                shell=False, timeout=10, check=False,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass


async def _wait_cancelled(cancel_event: object) -> None:
    while not _cancel_requested(cancel_event):
        await asyncio.sleep(0.1)


async def execute_program(
    source: str,
    *,
    call_tool: Callable[..., Any],
    allowed_tools: Iterable[str] | None = None,
    limits: PtcLimits | None = None,
    spill: Callable[[str, str], str | None] | None = None,
    cancel_event: object | None = None,
) -> dict[str, Any]:
    """Run a PTC program in an isolated child process and return its result.

    The program is validated in this process first (cheap fail-fast), then
    executed by a fresh ``python -I`` child. Tool calls travel back over a JSON
    line protocol and are dispatched by the caller's callback, so the registry,
    permission and approval policy remain authoritative. A CPU-bound program
    (``9**9**9``) or a memory blow-up cannot block the FastAPI event loop: the
    parent's wall-clock deadline kills the whole process tree.
    """
    active = limits if limits is not None else PtcLimits()
    validate_program(source, active)
    if _cancel_requested(cancel_event):
        raise PtcLimitExceeded("program cancelled before start", code="cancelled")

    allowed = None if allowed_tools is None else sorted(set(allowed_tools))
    config = {
        "source": source,
        "limits": asdict(active),
        "allowed_tools": allowed,
    }
    creationflags = 0
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        creationflags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        process = subprocess.Popen(
            [sys.executable, "-I", "-c", _child_bootstrap()],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=str(_child_root()),
            env=_child_env(),
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            shell=False,
            creationflags=creationflags,
        )
    except (OSError, ValueError) as exc:
        raise PtcProgramError(
            f"could not start the isolated PTC process: {exc}", code="child_start_failed"
        ) from exc

    job = None
    if sys.platform == "win32":
        try:
            from atlas.windows_job_sandbox import create_job_object

            job = create_job_object(
                memory_bytes=active.max_memory_bytes, active_processes=16,
            )
            job.assign(process.pid)
        except (ImportError, OSError, RuntimeError, AttributeError, ValueError):
            if job is not None:
                try:
                    job.close()
                except (OSError, RuntimeError, AttributeError):
                    pass
            job = None

    state: dict[str, int] = {"tool_calls": 0}

    async def send(message: dict[str, Any]) -> None:
        if process.stdin is None:
            raise PtcProgramError("child stdin is unavailable", code="child_exit")
        try:
            process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            process.stdin.flush()
        except (OSError, ValueError) as exc:
            raise PtcProgramError("child process closed its input", code="child_exit") from exc

    async def handle_call(message: dict[str, Any]) -> None:
        call_id = message.get("id")
        name = str(message.get("name") or "")
        arguments = message.get("args")
        payload = dict(arguments) if isinstance(arguments, dict) else {}
        state["tool_calls"] += 1
        if state["tool_calls"] > active.max_tool_calls:
            await send({
                "type": "result", "id": call_id, "ok": False,
                "error": "tool call limit exceeded", "code": "tool_call_limit",
            })
            return
        try:
            outcome = call_tool(name, payload)
            if inspect.isawaitable(outcome):
                outcome = await outcome
            safe = json.loads(_serialize_result(outcome))
            await send({"type": "result", "id": call_id, "ok": True, "result": safe})
        except asyncio.CancelledError:
            raise
        except PtcError as exc:
            await send({
                "type": "result", "id": call_id, "ok": False,
                "error": str(exc), "code": exc.code,
            })
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
                TimeoutError) as exc:
            await send({
                "type": "result", "id": call_id, "ok": False,
                "error": f"{type(exc).__name__}: {exc}", "code": "tool_call_failed",
            })

    async def pump() -> dict[str, Any]:
        await send({"type": "config", **config})
        while True:
            if process.stdout is None:
                raise PtcProgramError("child stdout is unavailable", code="child_exit")
            line = await asyncio.to_thread(process.stdout.readline)
            if not line:
                raise PtcProgramError("PTC child exited without a result", code="child_exit")
            try:
                message = json.loads(line)
            except ValueError as exc:
                raise PtcProgramError("PTC child emitted malformed output", code="child_protocol") from exc
            if not isinstance(message, dict):
                raise PtcProgramError("PTC child emitted a non-object message", code="child_protocol")
            kind = message.get("type")
            if kind == "call":
                await handle_call(message)
            elif kind == "done":
                return message
            elif kind == "error":
                detail = str(message.get("detail") or "program failed")
                code = str(message.get("code") or "program_error")
                if code in {"loop_limit", "tool_call_limit", "timeout", "cancelled"}:
                    raise PtcLimitExceeded(detail, code=code)
                if code in {"validation_error", "forbidden_name", "forbidden_syntax",
                            "node_not_allowed", "dunder_attribute", "forbidden_attribute",
                            "unsafe_string", "syntax_error", "node_limit",
                            "tool_not_allowed", "recursive_tool_call", "invalid_tool_name",
                            "invalid_arguments"}:
                    raise PtcValidationError(detail, code=code)
                raise PtcProgramError(detail, code=code)
            else:
                raise PtcProgramError(
                    f"unexpected child message type: {kind}", code="child_protocol",
                )

    pump_task = asyncio.create_task(pump())
    cancel_task = (
        asyncio.create_task(_wait_cancelled(cancel_event))
        if cancel_event is not None else None
    )
    wait_set = {pump_task, cancel_task} if cancel_task is not None else {pump_task}
    try:
        done, _pending = await asyncio.wait(
            wait_set,
            timeout=active.timeout_seconds + 1.0,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if cancel_task is not None and cancel_task in done:
            raise PtcLimitExceeded("program cancelled", code="cancelled")
        if pump_task not in done:
            raise PtcLimitExceeded(
                f"program timed out after {active.timeout_seconds:g}s", code="timeout",
            )
        message = pump_task.result()
    except PtcError as exc:
        exc.child_pid = process.pid
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
            TimeoutError) as exc:
        raise PtcProgramError(
            f"PTC child execution failed: {type(exc).__name__}: {exc}",
            code="child_failed",
        ) from exc
    finally:
        for task in (pump_task, cancel_task):
            if task is not None and not task.done():
                task.cancel()
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        _kill_process_tree(process, job)

    if not isinstance(message, dict):
        raise PtcProgramError("PTC child returned no result", code="child_protocol")
    value = message.get("result")
    text = _serialize_result(value)
    output_bytes = len(text.encode("utf-8"))
    spilled = False
    spill_ref: str | None = None
    result_value: Any
    if output_bytes > active.max_output_bytes:
        if spill is not None:
            ref = spill(text, _OUTPUT_KIND)
            spill_ref = ref if isinstance(ref, str) else None
            spilled = True
        result_value = _truncate_utf8(text, active.max_output_bytes)
    else:
        result_value = json.loads(text)

    return {
        "ok": True,
        "result": result_value,
        "tool_calls": int(message.get("tool_calls") or 0),
        "loop_iterations": int(message.get("loop_iterations") or 0),
        "output_bytes": output_bytes,
        "spilled": spilled,
        "spill_ref": spill_ref,
        "child_pid": int(process.pid),
    }


# The registry-facing name used by the tool engine.
run_tool_program = execute_program
