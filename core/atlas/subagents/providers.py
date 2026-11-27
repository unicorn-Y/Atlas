"""The six built-in transports.

``in-process-fork`` / ``in-process-spawn`` / ``sdk`` share one implementation:
they run an injected async child runner (Atlas's canonical
``AgentOrchestrator._run_atlas_subtask`` / ``SubagentManager.run``) as an
asyncio task. Fork seeds the child with the parent's completed-turn prefix;
spawn starts it fresh. Nothing in this module re-implements a model loop — that
would be the second execution path the consolidation is meant to delete.

``claude-code`` / ``codex`` / ``acp`` share :class:`ExternalCliProvider`, which
spawns a real child process with :func:`asyncio.create_subprocess_exec` and
normalizes its NDJSON frames. The command line is a documented default; a host
that already resolves an installed adapter (``atlas.agents.backends``) or a test
that needs a stub CLI injects ``argv`` instead.

Every provider exposes ``spec()`` so registration carries its capability
snapshot; a caller can therefore reject an unsupported request (structured
output, depth cap, cancellation) before any process or session exists.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Callable, Mapping
from typing import Any

from atlas.subagents.errors import ProviderUnavailableError, SubagentLifecycleError
from atlas.subagents.events import (
    EVENT_ERROR,
    EVENT_PROGRESS,
    EVENT_RESULT,
    SubagentEvent,
    clip_text,
)
from atlas.subagents.process import DEFAULT_GRACE_S, ExternalCliProcess
from atlas.subagents.protocol import (
    ProviderCapabilities,
    SubagentCreateRequest,
    SubagentResult,
)
from atlas.subagents.registry import ProviderSpec
from atlas.subagents.worktree import WorktreeBinding

__all__ = [
    "AcpProvider",
    "ClaudeCodeProvider",
    "CodexProvider",
    "ExternalCliProvider",
    "InProcessForkProvider",
    "InProcessHandle",
    "InProcessProvider",
    "InProcessSpawnProvider",
    "SdkProvider",
]

#: Bound on the model-facing output the in-process adapter aggregates.
MAX_OUTPUT_CHARS = 400_000


class InProcessHandle:
    """Handle over one injected async child runner (no process of its own)."""

    def __init__(
        self,
        *,
        provider_id: str,
        request: SubagentCreateRequest,
        runner: Callable[..., Any],
        fork_context: bool = False,
        seed: tuple[str, ...] = (),
        message_capable: bool = True,
    ) -> None:
        self.provider_id = provider_id
        self.subtask_id = request.subtask_id
        self.fork_context = fork_context
        self._request = request
        self._runner = runner
        self._seed = seed
        self._events: list[SubagentEvent] = []
        self._inbox: asyncio.Queue[str] = asyncio.Queue()
        self._message_capable = message_capable
        self._task: asyncio.Task[None] | None = None
        self._result: SubagentResult | None = None
        self._started_at = time.monotonic()
        self._cancelled = False
        self._cancel_reason = ""
        self._disposed = False

    # -- introspection --

    @property
    def events(self) -> tuple[SubagentEvent, ...]:
        return tuple(self._events)

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    @property
    def disposed(self) -> bool:
        return self._disposed

    @property
    def done(self) -> bool:
        return self._task is not None and self._task.done()

    def poll(self) -> int | None:
        """``0`` once the child runner settled; ``None`` while it runs."""
        return None if self._task is None or not self._task.done() else 0

    # -- lifecycle --

    async def start(self) -> InProcessHandle:
        if self._task is not None:
            raise SubagentLifecycleError("handle already started", code="already_started")
        self._task = asyncio.create_task(
            self._run(), name=f"subagent-{self.provider_id}:{self.subtask_id}",
        )
        return self

    async def message(self, text: str) -> None:
        if not self._message_capable:
            raise SubagentLifecycleError(
                f"{self.provider_id} does not accept post-creation messages",
                code="message_unsupported",
            )
        body = str(text or "")
        if not body.strip():
            raise SubagentLifecycleError("message body is required", code="message_empty")
        if self._disposed or (self._task is not None and self._task.done()):
            raise SubagentLifecycleError("child has already finished", code="child_exited")
        self._inbox.put_nowait(body)

    async def wait(self) -> SubagentResult:
        if self._result is not None:
            return self._result
        if self._task is None:
            raise SubagentLifecycleError("child is not started", code="not_started")
        try:
            await self._task
        except asyncio.CancelledError:
            if not self._cancelled:
                raise
            return self._result or self._cancelled_result()
        return self._result or self._failed_result("child runner produced no result")

    async def cancel(self, reason: str = "") -> None:
        self._cancelled = True
        self._cancel_reason = str(reason or "")
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        try:
            await self.cancel("dispose")
        finally:
            self._drain_inbox()
            if self._request.permission.worktree is not None:
                self._request.permission.worktree.release()

    # -- internals --

    def _drain_inbox(self) -> None:
        while True:
            try:
                self._inbox.get_nowait()
            except asyncio.QueueEmpty:
                return

    def _append(self, kind: str, data: dict[str, Any]) -> None:
        self._events.append(SubagentEvent(kind=kind, data=data, seq=len(self._events)))

    async def _run(self) -> None:
        scope = self._request.permission
        options: dict[str, Any] = {
            "permission_mode": scope.permission_mode,
            "permission_scope_id": scope.scope_id,
            "parent_scope_id": scope.parent_scope_id,
            "agent_type": scope.agent_type,
            "agent_role": scope.role,
            "memory_namespace": scope.memory_namespace,
            "depth": scope.depth,
            "tool_deny": sorted(scope.tool_deny),
            "subagent_provider": self.provider_id,
            "subagent_fork_context": self.fork_context,
        }
        if scope.tool_allow is not None:
            options["tool_allow"] = sorted(scope.tool_allow)
        if self._seed:
            options["parent_context_prefix"] = list(self._seed)
        if self._message_capable:
            options["steer_queue"] = self._inbox

        async def on_progress(text: str) -> None:
            value = clip_text(text, 4_000)
            if value.strip():
                self._append(EVENT_PROGRESS, {"text": value, "stream": "in-process"})

        try:
            outcome = self._runner(
                goal=self._request.goal,
                context=self._request.context,
                cwd=self._request.cwd,
                subtask_id=self._request.subtask_id,
                atlas_options=options,
                on_progress=on_progress,
            )
            if inspect.isawaitable(outcome):
                outcome = await outcome
            self._result = self._from_outcome(outcome)
        except asyncio.CancelledError:
            self._result = self._cancelled_result()
            raise
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError,
                ImportError, AssertionError, TimeoutError) as exc:
            self._result = self._failed_result(f"{type(exc).__name__}: {exc}")

    def _from_outcome(self, outcome: Any) -> SubagentResult:
        if not isinstance(outcome, Mapping):
            return self._failed_result("child runner returned a non-mapping result")
        status = str(outcome.get("status") or "failed")
        output = clip_text(outcome.get("result") or outcome.get("output") or "", MAX_OUTPUT_CHARS)
        tokens = outcome.get("tokens") if isinstance(outcome.get("tokens"), Mapping) else None
        if status == "cancelled":
            return self._cancelled_result()
        if status == "completed":
            self._append(EVENT_RESULT, {
                "text": output, "usage": dict(tokens) if tokens else None,
            })
            return self._result_object(
                status="completed", output=output, error=None,
                session_id=str(outcome.get("session_id") or "") or None,
            )
        self._append(EVENT_ERROR, {"message": output or f"child finished {status}"})
        return self._result_object(
            status="failed", output=output, error=output or f"child finished {status}",
            session_id=str(outcome.get("session_id") or "") or None,
        )

    def _result_object(
        self,
        *,
        status: str,
        output: str,
        error: str | None,
        session_id: str | None = None,
    ) -> SubagentResult:
        return SubagentResult(
            status=status,
            output=output,
            events=tuple(self._events),
            exit_code=None,
            error=error,
            duration_ms=int((time.monotonic() - self._started_at) * 1000),
            session_id=session_id,
            cancelled=status == "cancelled",
            scope_id=self._request.permission.scope_id,
        )

    def _cancelled_result(self) -> SubagentResult:
        return self._result_object(
            status="cancelled", output="", error="cancelled",
        )

    def _failed_result(self, message: str) -> SubagentResult:
        self._append(EVENT_ERROR, {"message": clip_text(message, 4_000)})
        return self._result_object(status="failed", output="", error=clip_text(message, 4_000))


class InProcessProvider:
    """Base for the in-process transports (fork, spawn and SDK)."""

    provider_id = "in-process-spawn"
    fork_context = False
    _message_capable = True
    _worktree = True
    _output_schema = True
    _depth_limit = True

    def __init__(
        self,
        runner: Callable[..., Any] | None = None,
        *,
        provider_id: str | None = None,
        seed_prefix: Callable[[SubagentCreateRequest], tuple[str, ...]] | None = None,
    ) -> None:
        if provider_id is not None:
            self.provider_id = str(provider_id)
        self._runner = runner
        self._seed_prefix = seed_prefix

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            streaming=True,
            cancel=True,
            worktree=self._worktree,
            fork_context=self.fork_context,
            external_process=False,
            message=self._message_capable,
            output_schema=self._output_schema,
            depth_limit=self._depth_limit,
        )

    def spec(self) -> ProviderSpec:
        return ProviderSpec(
            provider_id=self.provider_id,
            factory=lambda: self,
            capabilities=self.capabilities,
            description=(
                "in-process child runner seeded with the parent's completed-turn prefix"
                if self.fork_context
                else "in-process child runner on a fresh conversation"
            ),
        )

    def seed(self, request: SubagentCreateRequest) -> tuple[str, ...]:
        """Provider-owned initial context contributed before the child starts."""
        if self._seed_prefix is None:
            return ()
        return tuple(str(item) for item in self._seed_prefix(request) if str(item).strip())

    async def create(self, request: SubagentCreateRequest) -> InProcessHandle:
        if self._runner is None:
            raise ProviderUnavailableError(
                f"{self.provider_id} requires a host child runner; none is configured",
                code="runner_not_configured",
            )
        handle = InProcessHandle(
            provider_id=self.provider_id,
            request=request,
            runner=self._runner,
            fork_context=self.fork_context,
            seed=self.seed(request),
            message_capable=self._message_capable,
        )
        return await handle.start()


class InProcessSpawnProvider(InProcessProvider):
    """Fresh child conversation on the same process; the cheapest transport."""

    provider_id = "in-process-spawn"
    fork_context = False


class InProcessForkProvider(InProcessProvider):
    """Child seeded with the parent's completed-turn prefix."""

    provider_id = "in-process-fork"
    fork_context = True


class SdkProvider(InProcessProvider):
    """Separate child runtime driven through an injected SDK runner.

    DSH's ``subagent-dsh-sdk`` creates a distinct child runtime in-process; it
    owns no worktree and cannot enforce an Atlas depth cap, so its capability
    snapshot says so instead of pretending parity with the native path.
    """

    provider_id = "sdk"
    fork_context = False
    _worktree = False
    _depth_limit = False


# -- external CLI transports --


def claude_code_argv(request: SubagentCreateRequest) -> tuple[str, ...]:
    """Default Claude Code command: non-interactive, streaming JSON output."""
    return ("claude", "-p", "--output-format", "stream-json", "--verbose", request.goal)


def codex_argv(request: SubagentCreateRequest) -> tuple[str, ...]:
    """Default Codex command: non-interactive ``exec`` with JSON events."""
    return ("codex", "exec", "--json", request.goal)


def acp_argv(_request: SubagentCreateRequest) -> tuple[str, ...]:
    """Default ACP command: Atlas's own ACP stdio bridge peer."""
    return ("atlas", "acp")


class ExternalCliProvider:
    """One external CLI transport with a fixed wire dialect."""

    provider_id = "claude-code"
    wire_profile = "claude-code"
    _default_argv: Callable[[SubagentCreateRequest], tuple[str, ...]] = staticmethod(
        claude_code_argv
    )

    def __init__(
        self,
        argv_builder: Callable[[SubagentCreateRequest], tuple[str, ...]] | None = None,
        *,
        env: Mapping[str, str] | None = None,
        grace_s: float | None = None,
        emit_stderr: bool = False,
        provider_id: str | None = None,
    ) -> None:
        if provider_id is not None:
            self.provider_id = str(provider_id)
        self._argv_builder = argv_builder or self._default_argv
        self._env = dict(env or {})
        self._grace_s = DEFAULT_GRACE_S if grace_s is None else float(grace_s)
        self._emit_stderr = bool(emit_stderr)

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            streaming=True,
            cancel=True,
            worktree=True,
            fork_context=False,
            external_process=True,
            message=True,
            # An external CLI owns its own schema/depth contract; Atlas cannot
            # enforce either one inside it, so it must not claim to.
            output_schema=False,
            depth_limit=False,
        )

    def spec(self) -> ProviderSpec:
        return ProviderSpec(
            provider_id=self.provider_id,
            factory=lambda: self,
            capabilities=self.capabilities,
            description=f"external {self.provider_id} CLI over NDJSON ({self.wire_profile})",
        )

    def build_argv(self, request: SubagentCreateRequest) -> tuple[str, ...]:
        if request.argv:
            return tuple(request.argv)
        argv = tuple(str(item) for item in self._argv_builder(request))
        if not argv:
            raise ProviderUnavailableError(
                f"{self.provider_id} has no command line; inject argv", code="argv_required",
            )
        return argv

    async def create(self, request: SubagentCreateRequest) -> ExternalCliProcess:
        worktree: WorktreeBinding | None = request.permission.worktree
        cwd = request.cwd
        if worktree is not None and worktree.bound:
            cwd = worktree.path
        process = ExternalCliProcess(
            provider_id=self.provider_id,
            wire_profile=self.wire_profile,
            argv=self.build_argv(request),
            subtask_id=request.subtask_id,
            cwd=cwd,
            env={**self._env, **dict(request.env)},
            grace_s=self._grace_s,
            timeout_s=request.timeout_s,
            worktree=worktree,
            scope_id=request.scope_id,
            emit_stderr=self._emit_stderr,
        )
        return await process.start()


class ClaudeCodeProvider(ExternalCliProvider):
    provider_id = "claude-code"
    wire_profile = "claude-code"
    _default_argv = staticmethod(claude_code_argv)


class CodexProvider(ExternalCliProvider):
    provider_id = "codex"
    wire_profile = "codex"
    _default_argv = staticmethod(codex_argv)


class AcpProvider(ExternalCliProvider):
    provider_id = "acp"
    wire_profile = "acp"
    _default_argv = staticmethod(acp_argv)
