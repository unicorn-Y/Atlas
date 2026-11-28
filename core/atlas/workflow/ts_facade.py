# SPDX-License-Identifier: Apache-2.0
"""Minimal TypeScript facade and the controlled Node runtime for workflows.

This is the Atlas counterpart of ZCode's ``dynamic-workflow/src/facade/dts.ts``
plus the sandbox half of its execution engine. It owns three things and nothing
else:

* the one ``.d.ts`` string the model writes against (``FACADE_DTS``), so the
  contract that typechecks and the contract Atlas documents cannot drift;
* the ``tsc --noEmit`` harness that typechecks an authored script against that
  facade in an isolated temporary directory, with a wall-clock bound and a
  bounded amount of captured output;
* the lowered source and the child Node process that runs it. The user script
  runs inside a ``vm`` context with only the facade globals, string code
  generation disabled and Node's permission model enabled, so ``require``,
  ``fs``, ``child_process`` and network-capable host modules are not reachable.

The protocol between the child and Atlas is newline-delimited JSON. The child
never sees an Atlas import, a session id or a filesystem handle; every effect it
wants goes through a request the Python side answers, and the caller decides
whether that request is journaled (it is, for asks and world reads).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence

__all__ = [
    "DEFAULT_COMPILE_TIMEOUT_S",
    "DEFAULT_RUN_TIMEOUT_S",
    "FACADE_DTS",
    "FACADE_FILE_NAME",
    "MAX_RUNTIME_LINE_BYTES",
    "MAX_RUNTIME_TOTAL_BYTES",
    "MAX_SCRIPT_BYTES",
    "PRELUDE",
    "TsAnalysisUnavailable",
    "TsCheckResult",
    "TsCompileResult",
    "TsDiagnostic",
    "TsHostError",
    "TsProject",
    "TsRunResult",
    "TsStop",
    "TsToolchain",
    "TsUnavailable",
    "find_toolchain",
    "lower_source",
    "run_capped_process",
    "run_ts_script",
    "supports_compiler_api",
    "toolchain_available",
    "typecheck_source",
    "validate_ask_result",
    "wrap_source",
]

#: File name the compiler sees for the facade. The analyzer decides "is this a
#: facade call" by comparing symbol declaration paths against it, so the name
#: must not change without changing the analyzer.
FACADE_FILE_NAME = "workflow-facade.d.ts"

#: The authored script is compiled inside an async function, exactly as ZCode
#: does: it may use top-level ``await`` and end in ``return <value>`` while
#: still being ordinary TypeScript that ``tsc`` accepts.
PRELUDE = "async function __atlas_main() {\n"
EPILOGUE = "\n}\n"

MAX_SCRIPT_BYTES = 64 * 1024
MAX_TSC_OUTPUT_BYTES = 256 * 1024
MAX_RUNTIME_LINE_BYTES = 16 * 1024 * 1024
MAX_RUNTIME_TOTAL_BYTES = 64 * 1024 * 1024
DEFAULT_COMPILE_TIMEOUT_S = 30.0
DEFAULT_RUN_TIMEOUT_S = 30 * 60.0

#: Upper bound on a subagent task prompt and its JSON-schema instruction, so one
#: script cannot turn a node into an unbounded model request.
MAX_ASK_PROMPT_BYTES = 1024 * 1024
MAX_ASK_SCHEMA_BYTES = 256 * 1024

_TS_EXTENSIONS = (".ts", ".mts", ".cts", ".tsx")


class TsUnavailable(RuntimeError):
    """No usable Node/TypeScript toolchain (or compiler API) on this machine."""

    code = "node_unavailable"


class TsAnalysisUnavailable(TsUnavailable):
    """A TypeScript install exists but does not expose the compiler API."""

    code = "typescript_api_unavailable"


class TsCompileError(RuntimeError):
    """The compiler could not be invoked or produced no output."""

    code = "compile_failed"


class TsHostError(RuntimeError):
    """A request from the child runtime could not be satisfied."""

    def __init__(self, code: str, message: str, *, details: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details


class TsStop(Exception):
    """Stop the whole runtime from inside a request handler (pause/cancel).

    A ``TsHostError`` rejects one ask and the script may catch it; this class is
    the harness decision, so it unwinds the interpreter loop instead.
    """

    def __init__(self, status: str, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class TsToolchain:
    """The located Node executable and TypeScript package."""

    node: str
    tsc: str
    typescript_root: str
    module_root: str
    version: str | None = None

    @property
    def sync_api(self) -> str | None:
        """Path to the TypeScript 7 ``unstable/sync`` API, when present."""
        candidate = Path(self.typescript_root) / "dist" / "api" / "sync" / "api.js"
        return str(candidate) if candidate.is_file() else None


@dataclass
class TsDiagnostic:
    """One compiler or analyzer diagnostic in original-script coordinates."""

    severity: str
    code: int | str
    line: int
    column: int
    message: str
    file: str = "workflow.ts"

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "code": self.code,
            "line": self.line,
            "column": self.column,
            "message": self.message,
            "file": self.file,
        }

    def render(self) -> str:
        return f"L{self.line}:C{self.column} {self.message}"


@dataclass
class TsCheckResult:
    """The outcome of one ``tsc --noEmit`` run."""

    ok: bool
    diagnostics: list[TsDiagnostic] = field(default_factory=list)
    duration_ms: int = 0
    error: str | None = None
    error_code: str | None = None


@dataclass
class TsCompileResult:
    """The emitted JavaScript and any diagnostics that blocked it."""

    ok: bool
    js_path: str | None = None
    diagnostics: list[TsDiagnostic] = field(default_factory=list)
    duration_ms: int = 0
    error: str | None = None
    error_code: str | None = None


@dataclass
class TsRunResult:
    """The terminal state of one controlled runtime execution."""

    status: str
    result: Any = None
    error: str | None = None
    error_code: str | None = None
    reports: list[Any] = field(default_factory=list)
    phases: list[str] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)
    duration_ms: int = 0


# ---------------------------------------------------------------------------
# The facade
# ---------------------------------------------------------------------------

FACADE_DTS = r"""
/**
 * Atlas dynamic-workflow facade. The whole model-facing API surface: a script
 * is ordinary TypeScript checked against these declarations, then run inside a
 * controlled Node context where only these names exist. There is no fs, no
 * process, no require and no network API.
 */

/** Persona of one subagent, fixed when agent() creates it. */
declare interface AgentOptions {
  /** System prompt describing the subagent's role. */
  system?: string;
  /** Model override; omitted = the run's model. */
  model?: string;
}

/** A subagent: one conversation reference whose asks the script awaits. */
declare interface Agent {
  readonly name: string;
  /**
   * Give the subagent one task. With a type argument the answer is a value of
   * type T, validated against a JSON Schema synthesized from T: strings,
   * numbers, booleans, arrays, plain objects and literal unions. Without one
   * the answer is the subagent's final reply text.
   */
  ask<T = string>(prompt: string): Promise<T>;
}

/**
 * Create a subagent. Every call starts a fresh context; share the returned
 * value to keep one. The name is shown to the user and used in journalled
 * events.
 */
declare function agent(name: string, options?: AgentOptions): Agent;

/** Read-only workspace access. Paths are workspace-relative; escapes reject. */
declare const files: {
  /** Sorted workspace-relative paths matching a glob, capped at 2000. */
  glob(pattern: string, options?: { maxResults?: number }): Promise<string[]>;
  /** Read one workspace file as UTF-8, capped at 1 MiB. */
  read(path: string, options?: { maxBytes?: number }): Promise<string>;
  /** Write one workspace file (creating parents), capped at 1 MiB. */
  write(path: string, content: string): Promise<{ path: string; bytes: number }>;
};

/** The working tree's status, as reported by git.status(). */
declare interface GitStatus {
  branch?: string;
  clean: boolean;
  staged: string[];
  unstaged: string[];
  untracked: string[];
}

/** One commit, as reported by git.log(). */
declare interface GitCommit {
  hash: string;
  subject: string;
  author: string;
  date: string;
}

/** Read-only git views; every call is journaled and replayed on resume. */
declare const git: {
  status(): Promise<GitStatus>;
  diff(base?: string, path?: string): Promise<string>;
  changedFiles(base?: string): Promise<string[]>;
  log(count?: number): Promise<GitCommit[]>;
};

/** The outcome of one world.run command, including nonzero exits. */
declare interface WorldRunResult {
  exitCode: number;
  stdout: string;
  stderr: string;
}

/** Run one command in the workspace, never through a shell. */
declare const world: {
  run(
    command: string,
    args?: string[],
    options?: { timeoutMs?: number },
  ): Promise<WorldRunResult>;
};

/** Publish one intermediate result; it reaches the run's result list. */
declare function report(item: unknown, artifactId?: string): void;

/** A published artifact reference. */
declare interface ArtifactRef {
  id: string;
  version: number;
}

/** Metadata every artifact kind accepts. */
declare interface ArtifactOptions {
  title?: string;
  description?: string;
  primary?: boolean;
}

/** What the user keeps after the run. */
declare const artifact: {
  file(id: string, path: string, options?: ArtifactOptions): Promise<ArtifactRef>;
  markdown(id: string, content: string, options?: ArtifactOptions): Promise<ArtifactRef>;
};

/** Mark a named stage; a display grouping with no execution semantics. */
declare function phase(name: string): void;

/** Emit one progress line for the user. */
declare function log(message: string): void;

/**
 * Internal lowering hook: records which facade call is executing so the host
 * can journal the right site. Declared here so the lowered source still
 * typechecks; user scripts must not reference it.
 */
declare function __atlas_site(siteId: string): void;
""".strip() + "\n"


def wrap_source(source: str) -> str:
    """Wrap the authored body in the async entry function the runtime calls."""
    return PRELUDE + source.rstrip("\n") + EPILOGUE


# ---------------------------------------------------------------------------
# Toolchain discovery
# ---------------------------------------------------------------------------


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _read_typescript_version(root: Path) -> str | None:
    package = root / "package.json"
    try:
        payload = json.loads(package.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    version = payload.get("version")
    return str(version) if isinstance(version, str) else None


def find_toolchain() -> TsToolchain | None:
    """Locate Node and a TypeScript package that ships ``lib/tsc.js``.

    Discovery is explicit and local: an environment override first, then the
    checkout's own ``node_modules`` (root and ``frontend``). Nothing is
    downloaded, and no global install is assumed.
    """
    node = os.environ.get("ATLAS_NODE_BIN") or shutil.which("node")
    if not node or not Path(node).is_file():
        return None

    candidates: list[Path] = []
    override = os.environ.get("ATLAS_TYPESCRIPT_ROOT")
    if override:
        candidates.append(Path(override))
    repo = _repo_root()
    candidates.extend(
        [
            repo / "node_modules" / "typescript",
            repo / "frontend" / "node_modules" / "typescript",
            Path.cwd() / "node_modules" / "typescript",
        ]
    )
    seen: set[str] = set()
    for root in candidates:
        try:
            resolved = root.resolve()
        except OSError:
            continue
        key = str(resolved).casefold()
        if key in seen:
            continue
        seen.add(key)
        tsc = resolved / "lib" / "tsc.js"
        if not tsc.is_file():
            continue
        module_root = resolved.parent.parent
        return TsToolchain(
            node=str(node),
            tsc=str(tsc),
            typescript_root=str(resolved),
            module_root=str(module_root),
            version=_read_typescript_version(resolved),
        )
    return None


def supports_compiler_api(toolchain: TsToolchain | None = None) -> bool:
    """True when the located TypeScript exposes the compiler API we analyze with."""
    toolchain = toolchain or find_toolchain()
    if toolchain is None:
        return False
    return bool(toolchain.sync_api)


def toolchain_available() -> bool:
    """True when typecheck, analysis and execution can all run on this machine."""
    return supports_compiler_api(find_toolchain())


# ---------------------------------------------------------------------------
# Process execution with a wall-clock bound and an output cap
# ---------------------------------------------------------------------------


@dataclass
class ProcessOutcome:
    argv: list[str]
    returncode: int | None
    stdout: bytes
    stderr: bytes
    timed_out: bool
    overflow: bool
    duration_ms: int


def _hardened_env(temp_dir: Path) -> dict[str, str]:
    """A local-only environment: no proxy, no inherited Node options, temp HOME."""
    keep = {
        "PATH", "Path", "PATHEXT", "SystemRoot", "SYSTEMROOT", "windir", "WINDIR",
        "ComSpec", "COMSPEC", "TEMP", "TMP",
    }
    env = {key: value for key, value in os.environ.items() if key in keep}
    env.update(
        {
            "HOME": str(temp_dir),
            "USERPROFILE": str(temp_dir),
            "TMP": str(temp_dir),
            "TEMP": str(temp_dir),
            "APPDATA": str(temp_dir),
            "LOCALAPPDATA": str(temp_dir),
            "NODE_OPTIONS": "",
            "NODE_PATH": "",
            "TS_NODE_PROJECT": "",
            "HTTP_PROXY": "",
            "HTTPS_PROXY": "",
            "ALL_PROXY": "",
            "http_proxy": "",
            "https_proxy": "",
            "all_proxy": "",
            "NO_PROXY": "*",
            "no_proxy": "*",
        }
    )
    return env


async def run_capped_process(
    argv: Sequence[str],
    *,
    cwd: str | Path,
    env: Mapping[str, str],
    timeout_s: float,
    max_output_bytes: int = MAX_TSC_OUTPUT_BYTES,
) -> ProcessOutcome:
    """Run a child, killing it at the deadline or once output exceeds the cap."""
    started = time.monotonic()
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        env=dict(env),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert process.stdout is not None and process.stderr is not None
    state = {"total": 0, "overflow": False}
    lock = asyncio.Lock()

    async def drain(stream: asyncio.StreamReader) -> bytes:
        chunks: list[bytes] = []
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                break
            async with lock:
                state["total"] += len(chunk)
                if state["total"] > max_output_bytes:
                    state["overflow"] = True
                    if process.returncode is None:
                        process.kill()
                    break
            chunks.append(chunk)
        return b"".join(chunks)

    stdout_task = asyncio.create_task(drain(process.stdout))
    stderr_task = asyncio.create_task(drain(process.stderr))
    timed_out = False
    try:
        await asyncio.wait_for(
            asyncio.gather(stdout_task, stderr_task), timeout=max(0.05, timeout_s)
        )
    except (asyncio.TimeoutError, TimeoutError):
        timed_out = True
        if process.returncode is None:
            process.kill()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
    try:
        returncode = await asyncio.wait_for(process.wait(), timeout=5)
    except (asyncio.TimeoutError, TimeoutError):
        process.kill()
        returncode = await process.wait()
    return ProcessOutcome(
        argv=list(argv),
        returncode=returncode,
        stdout=stdout_task.result() if stdout_task.done() and not stdout_task.cancelled() else b"",
        stderr=stderr_task.result() if stderr_task.done() and not stderr_task.cancelled() else b"",
        timed_out=timed_out,
        overflow=bool(state["overflow"]),
        duration_ms=int((time.monotonic() - started) * 1000),
    )


# ---------------------------------------------------------------------------
# tsc project: typecheck and emit
# ---------------------------------------------------------------------------

_TS_ERROR_RE = re.compile(
    r"^(?P<file>.+?)\((?P<line>\d+),(?P<column>\d+)\):\s+"
    r"(?P<severity>error|warning)\s+TS(?P<code>\d+):\s+(?P<message>.*)$"
)
_TS_ERROR_COLON_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):(?P<column>\d+)\s+-\s+"
    r"(?P<severity>error|warning)\s+TS(?P<code>\d+):\s+(?P<message>.*)$"
)


def _script_line_count(source: str) -> int:
    return max(1, source.count("\n") + 1)


def _parse_tsc_output(
    output: str, *, source: str, wrapper_lines: int = 1
) -> list[TsDiagnostic]:
    """Parse tsc's diagnostics and map them back into original-script coordinates."""
    limit = _script_line_count(source)
    diagnostics: list[TsDiagnostic] = []
    for line in output.splitlines():
        match = _TS_ERROR_RE.match(line.strip()) or _TS_ERROR_COLON_RE.match(line.strip())
        if match is None:
            continue
        raw_line = int(match.group("line"))
        file = Path(match.group("file")).name
        if file == "workflow.ts":
            # A diagnostic on the wrapper's opening line is the script's line 1.
            mapped = raw_line - wrapper_lines if raw_line > wrapper_lines else 1
            mapped = min(max(1, mapped), limit)
        else:
            # tsconfig and library diagnostics keep their own coordinates; they
            # describe the harness, not the authored script.
            mapped = raw_line
        diagnostics.append(
            TsDiagnostic(
                severity=match.group("severity"),
                code=int(match.group("code")),
                line=mapped,
                column=int(match.group("column")),
                message=match.group("message").strip(),
                file=file,
            )
        )
    return diagnostics


def _tsconfig(no_emit: bool) -> dict[str, Any]:
    options: dict[str, Any] = {
        "strict": True,
        "target": "ES2022",
        "module": "commonjs",
        "lib": ["ES2022"],
        "types": [],
        "skipLibCheck": True,
        "noUncheckedIndexedAccess": False,
        "exactOptionalPropertyTypes": False,
        "forceConsistentCasingInFileNames": True,
        "allowJs": False,
        "pretty": False,
        "sourceMap": False,
        "declaration": False,
        "removeComments": False,
        "newLine": "lf",
    }
    if no_emit:
        options["noEmit"] = True
    return {
        "compilerOptions": options,
        "files": [FACADE_FILE_NAME, "workflow.ts"],
    }


def write_check_project(directory: str | Path, source: str) -> dict[str, str]:
    """Materialize facade, wrapped script and tsconfig in one isolated directory."""
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    facade = root / FACADE_FILE_NAME
    script = root / "workflow.ts"
    config = root / "tsconfig.json"
    facade.write_text(FACADE_DTS, encoding="utf-8", newline="\n")
    script.write_text(wrap_source(source), encoding="utf-8", newline="\n")
    config.write_text(
        json.dumps(_tsconfig(no_emit=True), indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return {
        "directory": str(root),
        "facade": str(facade),
        "script": str(script),
        "tsconfig": str(config),
    }


class TsProject:
    """One isolated TypeScript project that typechecks, emits and then runs.

    The project lives in the system temp directory, never in the workspace, so a
    model script cannot write next to the code it is being checked against. The
    ``cwd`` of every child process is the project directory.
    """

    def __init__(self, source: str, *, toolchain: TsToolchain | None = None) -> None:
        self.source = source
        self.toolchain = toolchain or find_toolchain()
        self.root = Path(tempfile.mkdtemp(prefix="atlas-ts-workflow-"))
        self.check_dir = self.root / "check"
        self.run_dir = self.root / "run"
        self._check_files: dict[str, str] | None = None
        self._js_path: str | None = None

    # -- lifecycle ---------------------------------------------------------
    def __enter__(self) -> "TsProject":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.cleanup()

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    # -- checks ------------------------------------------------------------
    def _require_toolchain(self) -> TsToolchain:
        if self.toolchain is None:
            raise TsUnavailable(
                "Node and TypeScript are required for a TypeScript workflow; "
                "set ATLAS_NODE_BIN / ATLAS_TYPESCRIPT_ROOT or install TypeScript "
                "under node_modules."
            )
        return self.toolchain

    def _write_check(self) -> dict[str, str]:
        if self._check_files is None:
            if len(self.source.encode("utf-8")) > MAX_SCRIPT_BYTES:
                raise ValueError(
                    f"script is over the {MAX_SCRIPT_BYTES}-byte limit"
                )
            self._check_files = write_check_project(self.check_dir, self.source)
        return self._check_files

    async def typecheck(self, *, timeout_s: float = DEFAULT_COMPILE_TIMEOUT_S) -> TsCheckResult:
        """Run the real compiler with ``--noEmit`` against the facade."""
        toolchain = self._require_toolchain()
        files = self._write_check()
        outcome = await run_capped_process(
            [toolchain.node, toolchain.tsc, "--noEmit", "--pretty", "false", "-p", "tsconfig.json"],
            cwd=files["directory"],
            env=_hardened_env(self.root),
            timeout_s=timeout_s,
            max_output_bytes=MAX_TSC_OUTPUT_BYTES,
        )
        if outcome.timed_out:
            return TsCheckResult(
                ok=False,
                duration_ms=outcome.duration_ms,
                error=f"typecheck timed out after {timeout_s:.1f}s",
                error_code="timeout",
            )
        if outcome.overflow:
            return TsCheckResult(
                ok=False,
                duration_ms=outcome.duration_ms,
                error="typecheck output exceeded the capture limit",
                error_code="output_limit_exceeded",
            )
        text = (outcome.stdout + b"\n" + outcome.stderr).decode("utf-8", "replace")
        diagnostics = _parse_tsc_output(text, source=self.source)
        ok = outcome.returncode == 0 and not any(
            item.severity == "error" for item in diagnostics
        )
        return TsCheckResult(
            ok=ok,
            diagnostics=diagnostics,
            duration_ms=outcome.duration_ms,
            error=None if ok else "TypeScript typecheck failed",
            error_code=None if ok else "typecheck_failed",
        )

    async def emit(
        self, lowered_source: str, *, timeout_s: float = DEFAULT_COMPILE_TIMEOUT_S
    ) -> TsCompileResult:
        """Emit JavaScript for the lowered script (type check is repeated)."""
        toolchain = self._require_toolchain()
        self.run_dir.mkdir(parents=True, exist_ok=True)
        (self.run_dir / FACADE_FILE_NAME).write_text(FACADE_DTS, encoding="utf-8", newline="\n")
        (self.run_dir / "workflow.ts").write_text(
            wrap_source(lowered_source), encoding="utf-8", newline="\n"
        )
        config = _tsconfig(no_emit=False)
        config["compilerOptions"].update(
            {
                "outDir": "out",
                "rootDir": ".",
                "noEmitOnError": True,
            }
        )
        (self.run_dir / "tsconfig.json").write_text(
            json.dumps(config, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        outcome = await run_capped_process(
            [toolchain.node, toolchain.tsc, "--pretty", "false", "-p", "tsconfig.json"],
            cwd=self.run_dir,
            env=_hardened_env(self.root),
            timeout_s=timeout_s,
            max_output_bytes=MAX_TSC_OUTPUT_BYTES,
        )
        if outcome.timed_out:
            return TsCompileResult(
                ok=False,
                duration_ms=outcome.duration_ms,
                error=f"compile timed out after {timeout_s:.1f}s",
                error_code="timeout",
            )
        if outcome.overflow:
            return TsCompileResult(
                ok=False,
                duration_ms=outcome.duration_ms,
                error="compile output exceeded the capture limit",
                error_code="output_limit_exceeded",
            )
        text = (outcome.stdout + b"\n" + outcome.stderr).decode("utf-8", "replace")
        diagnostics = _parse_tsc_output(text, source=lowered_source)
        js_path = self.run_dir / "out" / "workflow.js"
        if outcome.returncode != 0 or not js_path.is_file():
            message = "TypeScript compile failed"
            if not diagnostics:
                message = text.strip()[:2000] or message
            return TsCompileResult(
                ok=False,
                diagnostics=diagnostics,
                duration_ms=outcome.duration_ms,
                error=message,
                error_code="compile_failed",
            )
        self._js_path = str(js_path)
        return TsCompileResult(
            ok=True,
            js_path=str(js_path),
            diagnostics=diagnostics,
            duration_ms=outcome.duration_ms,
        )

    # -- runtime -----------------------------------------------------------
    def prepare_runtime(self, schemas: Mapping[str, Any]) -> dict[str, str]:
        """Write the runtime bootstrap and the schema table next to the emitted JS."""
        if self._js_path is None:
            raise TsCompileError("compile the project before preparing its runtime")
        self.run_dir.mkdir(parents=True, exist_ok=True)
        schema_path = self.run_dir / "schemas.json"
        schema_path.write_text(
            json.dumps(dict(schemas), ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
            newline="\n",
        )
        runtime_path = self.run_dir / "runtime.cjs"
        runtime_path.write_text(_RUNTIME_JS, encoding="utf-8", newline="\n")
        return {
            "runtime": str(runtime_path),
            "js": self._js_path,
            "schemas": str(schema_path),
            "directory": str(self.run_dir),
            "root": str(self.root),
        }


async def typecheck_source(
    source: str,
    *,
    timeout_s: float = DEFAULT_COMPILE_TIMEOUT_S,
    toolchain: TsToolchain | None = None,
) -> TsCheckResult:
    """Typecheck one script against the facade and clean up the temp project."""
    project = TsProject(source, toolchain=toolchain)
    try:
        return await project.typecheck(timeout_s=timeout_s)
    finally:
        project.cleanup()


# ---------------------------------------------------------------------------
# Lowering: give every facade call its stable site id
# ---------------------------------------------------------------------------


def lower_source(source: str, sites: Sequence[Mapping[str, Any]]) -> str:
    """Wrap each facade call as ``(__atlas_site("id"), <call>)``.

    The expression form preserves the original call exactly, including optional
    chains and short-circuiting, while putting the site id in scope at the
    moment the facade member is invoked. Splices are applied as ordered events
    so nested calls (``phase(log("x"))``) keep their nesting.
    """
    events: list[tuple[int, int, str]] = []
    spans: list[tuple[int, int, str]] = []
    for site in sites:
        try:
            start = int(site["start"])
            end = int(site["end"])
            site_id = str(site["id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("every site needs integer start/end and a string id") from exc
        if not (0 <= start < end <= len(source)):
            raise ValueError(f"site {site_id!r} has an out-of-range span")
        spans.append((start, end, site_id))
    spans.sort(key=lambda item: (item[0], -item[1]))
    for index in range(1, len(spans)):
        previous_start, previous_end, _ = spans[index - 1]
        start, end, _ = spans[index]
        if start < previous_end and not (start >= previous_start and end <= previous_end):
            raise ValueError("facade call sites overlap without nesting")
    for start, end, site_id in spans:
        encoded = json.dumps(site_id, ensure_ascii=False)
        events.append((start, 0, f"(__atlas_site({encoded}), "))
        events.append((end, 1, ")"))
    events.sort(key=lambda item: (item[0], item[1]))
    out: list[str] = []
    cursor = 0
    for position, _kind, text in events:
        if position < cursor:
            raise ValueError("facade call site events are not monotonic")
        out.append(source[cursor:position])
        out.append(text)
        cursor = position
    out.append(source[cursor:])
    return "".join(out)


# ---------------------------------------------------------------------------
# The child runtime
# ---------------------------------------------------------------------------

_RUNTIME_JS = r'''
"use strict";
// Atlas controlled workflow runtime. The user script is evaluated in a vm
// context with only the facade; this file is the only place that touches
// stdin/stdout, and Node's permission model restricts it to its own directory.
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const readline = require("node:readline");

const jsPath = path.resolve(process.argv[2]);
const schemasPath = path.resolve(process.argv[3]);
const schemasRaw = fs.readFileSync(schemasPath, "utf8");
const code = fs.readFileSync(jsPath, "utf8");

let nextId = 0;
const pending = new Map();
let terminal = false;

function writeLine(payload) {
  try {
    process.stdout.write(JSON.stringify(payload) + "\n");
    return true;
  } catch (error) {
    return false;
  }
}

function finish(payload, exitCode) {
  if (terminal) return;
  terminal = true;
  writeLine(payload);
  setTimeout(function () { process.exit(exitCode || 0); }, 20);
}

function request(payload) {
  return new Promise(function (resolve, reject) {
    const id = ++nextId;
    const message = Object.assign({ id: id }, payload);
    pending.set(id, { resolve: resolve, reject: reject });
    try {
      const encoded = JSON.stringify(message);
      process.stdout.write(encoded + "\n");
    } catch (error) {
      pending.delete(id);
      reject(new Error("workflow value is not JSON-serializable: " + String(error && error.message || error)));
    }
  });
}

const bridge = {
  call: function (kind, payload) {
    return request(Object.assign({ type: kind }, payload));
  },
  emit: function (event) {
    const message = Object.assign({ event: true }, event);
    if (!writeLine(message)) {
      throw new Error("workflow event is not JSON-serializable");
    }
  }
};

const input = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
input.on("line", function (line) {
  let message;
  try {
    message = JSON.parse(line);
  } catch (error) {
    return;
  }
  const waiter = pending.get(message.id);
  if (!waiter) return;
  pending.delete(message.id);
  if (message.ok) {
    waiter.resolve(message.result);
  } else {
    const info = message.error || {};
    const error = new Error(String(info.message || "workflow host request failed"));
    error.code = info.code || "host_error";
    if (info.details !== undefined) error.details = info.details;
    waiter.reject(error);
  }
});
input.on("close", function () {
  if (!terminal) finish({ event: true, type: "error", error: "runtime stdin closed", code: "runtime_exited" }, 1);
});

const bootstrap = [
  "(function (bridge) {",
  "  \"use strict\";",
  "  var SCHEMAS = " + schemasRaw + ";",
  "  var currentSite = null;",
  "  function site() { return currentSite; }",
  "  function text(value) { return String(value); }",
  "  function host(kind, payload) { return bridge.call(kind, payload); }",
  "  globalThis.__atlas_site = function (siteId) { currentSite = text(siteId); };",
  "  globalThis.agent = function (name, options) {",
  "    var created = currentSite;",
  "    var persona = (options && typeof options === 'object') ? options : {};",
  "    var agentName = (typeof name === 'string' && name.length > 0) ? name : text(created);",
  "    return Object.freeze({",
  "      name: agentName,",
  "      ask: function (prompt) {",
  "        var askSite = currentSite;",
  "        var schema = (askSite !== null && Object.prototype.hasOwnProperty.call(SCHEMAS, askSite))",
  "          ? SCHEMAS[askSite] : null;",
  "        return host('ask', {",
  "          siteId: askSite,",
  "          agentSite: created,",
  "          agent: agentName,",
  "          system: (typeof persona.system === 'string') ? persona.system : null,",
  "          model: (typeof persona.model === 'string') ? persona.model : null,",
  "          prompt: text(prompt),",
  "          schema: schema",
  "        });",
  "      }",
  "    });",
  "  };",
  "  globalThis.files = Object.freeze({",
  "    glob: function (pattern, options) {",
  "      return host('files.glob', { siteId: currentSite, pattern: text(pattern), options: options || null });",
  "    },",
  "    read: function (filePath, options) {",
  "      return host('files.read', { siteId: currentSite, path: text(filePath), options: options || null });",
  "    },",
  "    write: function (filePath, content) {",
  "      return host('files.write', { siteId: currentSite, path: text(filePath), content: text(content) });",
  "    }",
  "  });",
  "  globalThis.git = Object.freeze({",
  "    status: function () { return host('git.status', { siteId: currentSite }); },",
  "    diff: function (base, filePath) { return host('git.diff', { siteId: currentSite, base: base == null ? null : text(base), path: filePath == null ? null : text(filePath) }); },",
  "    changedFiles: function (base) { return host('git.changedFiles', { siteId: currentSite, base: base == null ? null : text(base) }); },",
  "    log: function (count) { return host('git.log', { siteId: currentSite, count: count == null ? null : Number(count) }); }",
  "  });",
  "  globalThis.world = Object.freeze({",
  "    run: function (command, args, options) {",
  "      var argv = Array.isArray(args) ? args.map(function (item) { return text(item); }) : [];",
  "      return host('world.run', { siteId: currentSite, command: text(command), args: argv, options: options || null });",
  "    }",
  "  });",
  "  globalThis.report = function (item, artifactId) {",
  "    bridge.emit({ type: 'report', siteId: currentSite, item: item, artifactId: artifactId == null ? null : text(artifactId) });",
  "  };",
  "  globalThis.artifact = Object.freeze({",
  "    file: function (id, filePath, options) {",
  "      return host('artifact.file', { siteId: currentSite, id: text(id), path: text(filePath), options: options || null });",
  "    },",
  "    markdown: function (id, content, options) {",
  "      return host('artifact.markdown', { siteId: currentSite, id: text(id), content: text(content), options: options || null });",
  "    }",
  "  });",
  "  globalThis.phase = function (name) {",
  "    bridge.emit({ type: 'phase', siteId: currentSite, name: text(name) });",
  "  };",
  "  globalThis.log = function (message) {",
  "    bridge.emit({ type: 'log', siteId: currentSite, message: text(message) });",
  "  };",
  "})(__bridge);",
].join("\n");

const sandbox = Object.create(null);
sandbox.__bridge = bridge;
const context = vm.createContext(sandbox, {
  codeGeneration: { strings: false, wasm: false },
  name: "atlas-workflow",
});
try {
  vm.runInContext(bootstrap, context, { filename: "atlas-facade.js" });
} finally {
  delete sandbox.__bridge;
  delete context.__bridge;
}

try {
  vm.runInContext(code, context, { filename: "workflow.js" });
  if (typeof context.__atlas_main !== "function") {
    throw new Error("compiled workflow has no entry function");
  }
  Promise.resolve(context.__atlas_main()).then(function (result) {
    finish({ event: true, type: "done", result: result === undefined ? null : result }, 0);
  }).catch(function (error) {
    finish({
      event: true,
      type: "error",
      error: String((error && error.message) || error),
      code: String((error && error.code) || "script_error"),
    }, 0);
  });
} catch (error) {
  finish({
    event: true,
    type: "error",
    error: String((error && error.message) || error),
    code: String((error && error.code) || "script_error"),
  }, 0);
}
'''


class _TsProcess:
    """Async line protocol over one Node runtime child."""

    def __init__(
        self,
        process: asyncio.subprocess.Process,
        *,
        stderr_task: asyncio.Task[bytes],
        max_line_bytes: int,
        max_total_bytes: int,
        deadline: float,
    ) -> None:
        self.process = process
        self.stderr_task = stderr_task
        self.max_line_bytes = max_line_bytes
        self.max_total_bytes = max_total_bytes
        self.deadline = deadline
        self.total_bytes = 0
        self.closed = False
        assert process.stdout is not None and process.stdin is not None

    async def receive(self) -> dict[str, Any]:
        assert self.process.stdout is not None
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TsHostError("timeout", "workflow runtime timed out")
        try:
            raw = await asyncio.wait_for(
                self.process.stdout.readline(), timeout=max(0.05, remaining)
            )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise TsHostError("timeout", "workflow runtime timed out") from exc
        except (ValueError, asyncio.LimitOverrunError) as exc:
            raise TsHostError(
                "output_limit_exceeded",
                f"workflow runtime produced a line over {self.max_line_bytes} bytes",
            ) from exc
        if not raw:
            raise TsHostError(
                "runtime_exited",
                "workflow runtime exited before sending a terminal event",
            )
        if len(raw) > self.max_line_bytes:
            raise TsHostError(
                "output_limit_exceeded",
                f"workflow runtime produced a line over {self.max_line_bytes} bytes",
            )
        self.total_bytes += len(raw)
        if self.total_bytes > self.max_total_bytes:
            raise TsHostError(
                "output_limit_exceeded",
                f"workflow runtime produced over {self.max_total_bytes} bytes",
            )
        try:
            message = json.loads(raw.decode("utf-8", "replace"))
        except ValueError as exc:
            raise TsHostError("protocol_error", "workflow runtime sent invalid JSON") from exc
        if not isinstance(message, dict):
            raise TsHostError("protocol_error", "workflow runtime sent a non-object message")
        return message

    async def send(self, payload: Mapping[str, Any]) -> None:
        if self.closed or self.process.stdin is None:
            raise TsHostError("runtime_exited", "workflow runtime is not running")
        try:
            encoded = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8") + b"\n"
        except (TypeError, ValueError) as exc:
            raise TsHostError("invalid_value", f"host response is not JSON: {exc}") from exc
        self.process.stdin.write(encoded)
        await self.process.stdin.drain()

    async def close(self) -> tuple[int | None, str]:
        """Stop the child and return (returncode, captured stderr)."""
        self.closed = True
        if self.process.returncode is None:
            try:
                if self.process.stdin is not None:
                    self.process.stdin.close()
            except (OSError, RuntimeError):
                pass
            try:
                await asyncio.wait_for(self.process.wait(), timeout=2)
            except (asyncio.TimeoutError, TimeoutError):
                self.process.kill()
                await self.process.wait()
        stderr = b""
        if self.stderr_task.done() and not self.stderr_task.cancelled():
            try:
                stderr = self.stderr_task.result()
            except BaseException:  # noqa: BLE001 - cleanup must not mask the run outcome
                stderr = b""
        return self.process.returncode, stderr.decode("utf-8", "replace")


async def _drain_stderr(process: asyncio.subprocess.Process, limit: int) -> bytes:
    assert process.stderr is not None
    captured = bytearray()
    while True:
        chunk = await process.stderr.read(65536)
        if not chunk:
            break
        if len(captured) < limit:
            captured.extend(chunk[: limit - len(captured)])
    return bytes(captured)


async def run_ts_script(
    project: TsProject,
    *,
    schemas: Mapping[str, Any],
    handler: Callable[[dict[str, Any]], Awaitable[Any]],
    timeout_s: float = DEFAULT_RUN_TIMEOUT_S,
    max_line_bytes: int = MAX_RUNTIME_LINE_BYTES,
    max_total_bytes: int = MAX_RUNTIME_TOTAL_BYTES,
    require_permission: bool = True,
    on_process: Callable[[asyncio.subprocess.Process], None] | None = None,
) -> TsRunResult:
    """Run the emitted script and answer every host request through ``handler``.

    ``handler`` receives protocol messages. A request (one with an ``id``) must
    return the value to send back; an event (``event: true``) is fire-and-forget
    and the return value is ignored. Raising :class:`TsHostError` rejects the
    request in the script, which is exactly how a failed ask behaves: the
    script may catch it, and an uncaught rejection ends the run.
    """
    toolchain = project._require_toolchain()  # noqa: SLF001 - same module's contract
    paths = project.prepare_runtime(schemas)
    started = time.monotonic()
    argv = [toolchain.node]
    if require_permission:
        allowed = Path(paths["directory"]).as_posix()
        argv.extend(
            [
                "--permission",
                f"--allow-fs-read={allowed}",
                f"--allow-fs-read={allowed}/*",
            ]
        )
    argv.extend([paths["runtime"], paths["js"], paths["schemas"]])
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=paths["directory"],
        env=_hardened_env(Path(paths["root"])),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=max_line_bytes + 1,
    )
    stderr_task = asyncio.create_task(
        _drain_stderr(process, MAX_TSC_OUTPUT_BYTES),
    )
    if on_process is not None:
        on_process(process)
    runtime = _TsProcess(
        process,
        stderr_task=stderr_task,
        max_line_bytes=max_line_bytes,
        max_total_bytes=max_total_bytes,
        deadline=time.monotonic() + max(0.1, timeout_s),
    )
    reports: list[Any] = []
    phases: list[str] = []
    logs: list[str] = []
    outcome = TsRunResult(status="failed", error="workflow runtime did not finish")
    try:
        while True:
            message = await runtime.receive()
            if message.get("event"):
                kind = str(message.get("type") or "")
                if kind == "done":
                    outcome = TsRunResult(
                        status="completed",
                        result=message.get("result"),
                        reports=reports,
                        phases=phases,
                        logs=logs,
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
                    break
                if kind == "error":
                    outcome = TsRunResult(
                        status="failed",
                        error=str(message.get("error") or "workflow script failed"),
                        error_code=str(message.get("code") or "script_error"),
                        reports=reports,
                        phases=phases,
                        logs=logs,
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
                    break
                if kind == "report":
                    reports.append(message.get("item"))
                elif kind == "phase":
                    name = str(message.get("name") or "")
                    if name and name not in phases:
                        phases.append(name)
                elif kind == "log":
                    logs.append(str(message.get("message") or ""))
                try:
                    await handler(message)
                except TsStop as stop:
                    outcome = TsRunResult(
                        status=stop.status,
                        error=str(stop),
                        error_code=stop.code,
                        reports=reports,
                        phases=phases,
                        logs=logs,
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
                    break
                except TsHostError as exc:
                    outcome = TsRunResult(
                        status="failed",
                        error=str(exc),
                        error_code=exc.code,
                        reports=reports,
                        phases=phases,
                        logs=logs,
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - a host event fault ends the run
                    outcome = TsRunResult(
                        status="failed",
                        error=f"{type(exc).__name__}: {exc}",
                        error_code="host_error",
                        reports=reports,
                        phases=phases,
                        logs=logs,
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
                    break
                continue
            request_id = message.get("id")
            if not isinstance(request_id, int):
                raise TsHostError("protocol_error", "workflow runtime sent a request without an id")
            try:
                result = await handler(message)
            except TsStop as stop:
                outcome = TsRunResult(
                    status=stop.status,
                    error=str(stop),
                    error_code=stop.code,
                    reports=reports,
                    phases=phases,
                    logs=logs,
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
                break
            except TsHostError as exc:
                await runtime.send(
                    {
                        "id": request_id,
                        "ok": False,
                        "error": {
                            "code": exc.code,
                            "message": str(exc),
                            "details": exc.details,
                        },
                    }
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - turn host faults into a named rejection
                await runtime.send(
                    {
                        "id": request_id,
                        "ok": False,
                        "error": {
                            "code": "host_error",
                            "message": f"{type(exc).__name__}: {exc}",
                        },
                    }
                )
            else:
                await runtime.send({"id": request_id, "ok": True, "result": result})
    except TsHostError as exc:
        outcome = TsRunResult(
            status="failed",
            error=str(exc),
            error_code=exc.code,
            reports=reports,
            phases=phases,
            logs=logs,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    finally:
        returncode, stderr = await runtime.close()
        if outcome.status != "completed" and outcome.error and stderr.strip():
            outcome.error = f"{outcome.error} ({stderr.strip()[:1000]})"
        if outcome.status == "failed" and outcome.error_code is None:
            outcome.error_code = "runtime_exited" if returncode not in (0, None) else "script_error"
        outcome.duration_ms = outcome.duration_ms or int((time.monotonic() - started) * 1000)
    return outcome


# ---------------------------------------------------------------------------
# Ask-result validation
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"^```[A-Za-z0-9_-]*\s*\n?(?P<body>.*?)\n?```\s*$", re.DOTALL)


def _loads_first_json(text: str) -> Any:
    """Parse one JSON value, tolerating markdown fences and leading prose."""
    stripped = text.strip()
    fenced = _FENCE_RE.match(stripped)
    if fenced:
        stripped = fenced.group("body").strip()
    try:
        return json.loads(stripped)
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    for index, character in enumerate(stripped):
        if character not in "[{":
            continue
        try:
            value, _end = decoder.raw_decode(stripped[index:])
            return value
        except ValueError:
            continue
    raise TsHostError(
        "invalid_json",
        "subagent answer is not valid JSON",
        details={"answer": text[:500]},
    )


def validate_ask_result(schema: Mapping[str, Any], text: Any) -> Any:
    """Parse and validate a typed ask answer against its synthesized schema."""
    if not isinstance(text, str):
        value = text
    else:
        value = _loads_first_json(text)
    try:
        from jsonschema import Draft202012Validator
    except ImportError as exc:  # pragma: no cover - declared dependency
        raise TsHostError(
            "schema_validator_unavailable",
            "jsonschema is required to validate typed workflow asks",
        ) from exc
    validator = Draft202012Validator(dict(schema))
    errors = sorted(validator.iter_errors(value), key=lambda item: list(item.path))
    if not errors:
        return value
    rendered = []
    for error in errors[:5]:
        path = "$" + "".join(
            f"[{part}]" if isinstance(part, int) else f".{part}"
            for part in error.path
        )
        rendered.append(f"{path}: {error.message}")
    raise TsHostError(
        "schema_validation_failed",
        "subagent answer does not match the ask schema: " + "; ".join(rendered),
        details={"violations": rendered},
    )


def script_language_from_path(path: str) -> str | None:
    """Return ``typescript`` for a ``.ts``-family path, else ``None``."""
    suffix = Path(path).suffix.casefold()
    return "typescript" if suffix in _TS_EXTENSIONS else None
