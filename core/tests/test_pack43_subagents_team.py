"""PACK-43: unified subagent providers and deterministic team coordination.

Everything here is ``@pytest.mark.unit`` in the lane sense (no network, no
provider, no real Atlas session) while still exercising **real child
processes**: the external-CLI tests write a stub CLI into ``tmp_path`` and spawn
it through ``asyncio.create_subprocess_exec``, then cancel it mid-stream and
assert the process is reaped. A refusing stub would not prove the seam.

Covered contracts:

* the six stable provider ids and their deterministic registry order;
* one lifecycle (``create`` / ``message`` / ``wait`` / ``cancel`` / ``dispose``)
  over in-process, Claude Code, Codex, ACP and SDK transports;
* monotonic child authority (subset-only permissions, typed escalation errors,
  a worktree binding that can never delete the repository);
* team broadcast order is sorted and hash-seed independent, claims are
  idempotent per owner, dispatch respects dependencies, and a dispatch
  round-trip updates the board and emits ``team.updated``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from atlas.engine.kernel.subagents import SubagentManager, register_subagent_providers
from atlas.subagents import (
    EVENT_ASSISTANT_TEXT,
    EVENT_ERROR,
    EVENT_PROGRESS,
    EVENT_RESULT,
    EVENT_TOOL_CALL,
    PROVIDER_IDS,
    AcpProvider,
    ClaudeCodeProvider,
    CodexProvider,
    ExternalCliProcess,
    InProcessForkProvider,
    InProcessSpawnProvider,
    PermissionEscalationError,
    PermissionScope,
    ProviderCapabilities,
    ProviderConflictError,
    ProviderNotFoundError,
    ProviderRegistrationError,
    ProviderSpec,
    ProviderUnavailableError,
    SdkProvider,
    SubagentCreateRequest,
    SubagentLifecycleError,
    SubagentRegistry,
    WorktreeBinding,
    WorktreeBindingError,
    build_default_registry,
    is_subset,
)
from atlas.team import TeamAgentRunner, TeamConflictError, TeamCoordinator, TeamRunner, TeamStore

pytestmark = pytest.mark.unit

#: sha256 of the exact JSON broadcast sequence produced by
#: ``test_broadcast_delivery_is_sorted_and_hash_seed_independent``. It is a
#: literal so a change in delivery order fails the test as well as the equality
#: assertion, and so the same value can be compared across PYTHONHASHSEED runs.
BROADCAST_DIGEST = "2c9c543ae25ebca4f2ef04712b81e722f77b974cb44b3b0cb95b1f4b274b9588"
BROADCAST_TEAM_ID = "team-broadcast-43"

_STUB_CLI = r'''
import json
import sys
import time


def emit(payload):
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


mode = sys.argv[1] if len(sys.argv) > 1 else "stream"

if mode == "claude-stream":
    emit({"type": "system", "subtype": "init", "session_id": "stub-session"})
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "first line"}]}})
    emit({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "call-1", "name": "local_file", "input": {"action": "read"}},
    ]}})
    emit({"type": "result", "subtype": "success", "is_error": False,
          "result": "final answer", "usage": {"input_tokens": 3, "output_tokens": 5}})
elif mode == "codex-stream":
    emit({"type": "thread.started", "thread_id": "t1"})
    emit({"type": "item.started",
          "item": {"id": "c1", "type": "command_execution", "command": "echo hi"}})
    emit({"type": "item.completed", "item": {"type": "agent_message", "text": "codex says"}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 2, "output_tokens": 4}})
elif mode == "acp-stream":
    emit({"jsonrpc": "2.0", "method": "session/update", "params": {
        "sessionId": "s1",
        "update": {"sessionUpdate": "agent_message_chunk",
                   "content": {"type": "text", "text": "acp says"}}}})
    emit({"jsonrpc": "2.0", "method": "session/update", "params": {
        "sessionId": "s1",
        "update": {"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "Read file"}}})
    emit({"jsonrpc": "2.0", "id": 1, "result": {"stopReason": "end_turn"}})
elif mode == "slow":
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "partial"}]}})
    deadline = time.time() + 120
    while time.time() < deadline:
        time.sleep(0.2)
elif mode == "error":
    emit({"type": "error", "message": "model exploded"})
    sys.exit(3)
elif mode == "echo":
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        if line == "exit":
            break
        emit({"type": "assistant",
              "message": {"content": [{"type": "text", "text": "echo:" + line}]}})
    emit({"type": "result", "subtype": "success", "is_error": False, "result": "echo done"})
elif mode == "noise":
    print("not a json banner")
    emit({"type": "result", "subtype": "success", "is_error": False, "result": "after noise"})
else:
    emit({"type": "error", "message": "unknown mode"})
'''


# -- fixtures --


@pytest.fixture()
def store(tmp_path: Path) -> TeamStore:
    value = TeamStore(tmp_path / "teams.db")
    yield value
    value.close()


@pytest.fixture()
def stub_argv(tmp_path: Path):
    """Write the stub CLI once and return ``(mode) -> argv`` for it."""
    directory = tmp_path / "stub-cli"
    directory.mkdir()
    script = directory / "cli.py"
    script.write_text(_STUB_CLI, encoding="utf-8")

    def build(mode: str) -> tuple[str, ...]:
        # ``sys.executable`` keeps the stub runnable on every platform, and the
        # tokenized argv is what the production adapter passes to exec (never a
        # shell string).
        return (sys.executable, str(script), mode)

    return build


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    (path / "README.md").write_text("user repository\n", encoding="utf-8")
    return path


@pytest.fixture()
def worktree_base(tmp_path: Path) -> Path:
    return tmp_path / "worktrees"


class RecordingRunner:
    """In-process child runner with the kernel's ``SubagentManager.run`` shape."""

    def __init__(self, outcome: dict[str, Any] | None = None, delay: float = 0.0) -> None:
        self.outcome = outcome or {
            "status": "completed", "result": "child done", "session_id": "sess-42",
        }
        self.delay = delay
        self.calls: list[dict[str, Any]] = []
        self.observed: list[str] = []

    async def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        queue = kwargs["atlas_options"].get("steer_queue")
        if queue is not None:
            try:
                self.observed.append(await asyncio.wait_for(queue.get(), timeout=0.3))
            except TimeoutError:
                pass
        await kwargs["on_progress"]("step one")
        if self.delay:
            await asyncio.sleep(self.delay)
        return dict(self.outcome)


def _child_scope(**kwargs: Any) -> PermissionScope:
    """A genuine child scope: derived from a root scope, so depth is 1."""
    return PermissionScope(scope_id="root-scope").tighten(scope_id="child-scope", **kwargs)


def _request(
    *,
    subtask_id: str = "sub-1",
    scope: PermissionScope | None = None,
    argv: tuple[str, ...] = (),
    cwd: str | None = None,
    goal: str = "Do the work",
    context: str | None = "ctx",
) -> SubagentCreateRequest:
    return SubagentCreateRequest(
        goal=goal,
        subtask_id=subtask_id,
        permission=scope or _child_scope(),
        context=context,
        cwd=cwd,
        argv=argv,
    )


async def _until(predicate, *, timeout: float = 5.0) -> None:
    """Poll ``predicate`` until true, failing the test on timeout."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was never satisfied")


# -- registry: ids, ordering, metadata, factory validation --


def test_registry_ids_are_canonical_and_registration_order_independent() -> None:
    forward = build_default_registry()
    reverse = SubagentRegistry(list(reversed(forward.specs())))

    assert forward.provider_ids() == PROVIDER_IDS
    assert reverse.provider_ids() == PROVIDER_IDS
    assert tuple(forward.provider_ids()) == tuple(reverse.provider_ids())


def test_registry_lists_extra_providers_after_the_canonical_six() -> None:
    registry = build_default_registry()
    registry.register(InProcessSpawnProvider(None, provider_id="zz-extra").spec())
    registry.register(InProcessSpawnProvider(None, provider_id="aa-extra").spec())

    ids = registry.provider_ids()
    assert ids[: len(PROVIDER_IDS)] == PROVIDER_IDS
    assert ids[len(PROVIDER_IDS):] == ("aa-extra", "zz-extra")


def test_registry_capability_metadata_distinguishes_transports() -> None:
    registry = build_default_registry()

    assert registry.capabilities("in-process-fork").fork_context is True
    assert registry.capabilities("in-process-spawn").fork_context is False
    for provider_id in ("claude-code", "codex", "acp"):
        capabilities = registry.capabilities(provider_id)
        assert capabilities.external_process is True
        assert capabilities.message is True
        # An external CLI owns its own schema and depth contract.
        assert capabilities.output_schema is False
        assert capabilities.depth_limit is False
    assert registry.capabilities("sdk").external_process is False
    assert registry.capabilities("sdk").worktree is False

    described = {row["provider_id"]: row for row in registry.describe_all()}
    assert list(described) == list(PROVIDER_IDS)
    assert described["acp"]["capabilities"]["external_process"] is True
    assert described["acp"]["description"].startswith("external acp CLI")


def test_registry_rejects_duplicates_bad_ids_and_bad_factories() -> None:
    registry = SubagentRegistry()
    registry.register(InProcessSpawnProvider(None).spec())

    with pytest.raises(ProviderConflictError):
        registry.register(InProcessSpawnProvider(None).spec())

    with pytest.raises(ProviderRegistrationError):
        ProviderSpec(provider_id="9bad id", factory=lambda: None,
                     capabilities=ProviderCapabilities())
    with pytest.raises(ProviderRegistrationError):
        ProviderSpec(provider_id="ok-id", factory="not callable",  # type: ignore[arg-type]
                     capabilities=ProviderCapabilities())
    with pytest.raises(ProviderRegistrationError):
        ProviderSpec(provider_id="ok-id", factory=lambda: None,
                     capabilities={"streaming": True})  # type: ignore[arg-type]

    registry.register(ProviderSpec(
        provider_id="bogus", factory=lambda: object(), capabilities=ProviderCapabilities(),
    ))
    with pytest.raises(ProviderRegistrationError):
        registry.build("bogus")

    registry.register(ProviderSpec(
        provider_id="mislabelled",
        factory=lambda: InProcessSpawnProvider(None, provider_id="other"),
        capabilities=ProviderCapabilities(),
    ))
    with pytest.raises(ProviderRegistrationError):
        registry.build("mislabelled")


def test_registry_lookup_and_missing_runner_are_typed() -> None:
    registry = build_default_registry()

    with pytest.raises(ProviderNotFoundError) as missing:
        registry.require("nope")
    assert missing.value.code == "provider_not_found"
    assert missing.value.provider_id == "nope"

    with pytest.raises(ProviderUnavailableError) as unavailable:
        asyncio.run(registry.create("in-process-spawn", _request()))
    assert unavailable.value.code == "runner_not_configured"


# -- permissions: monotonic tightening --


def test_child_scope_records_parent_and_only_narrows() -> None:
    parent = PermissionScope(
        scope_id="parent-scope",
        permission_mode="ask_writes",
        tool_allow=frozenset({"read_file", "local_file", "bash"}),
    )
    child = parent.tighten(
        scope_id="child-scope",
        permission_mode="read_only",
        tool_allow=["read_file"],
        tool_deny=["bash"],
    )

    assert child.parent_scope_id == "parent-scope"
    assert child.depth == parent.depth + 1
    assert child.permission_mode == "read_only"
    assert child.tool_allow == frozenset({"read_file"})
    assert child.tool_deny == frozenset({"bash"})
    assert child.allows("read_file") is True
    assert child.allows("local_file") is False
    assert child.allows("bash") is False
    assert is_subset(child, parent) is True
    assert is_subset(parent, child) is False
    snapshot = child.as_dict()
    assert snapshot["parent_scope_id"] == "parent-scope"
    assert snapshot["tool_allow"] == ["read_file"]


def test_permission_escalation_is_refused_with_a_typed_error() -> None:
    parent = PermissionScope(
        scope_id="parent-scope",
        permission_mode="ask_writes",
        tool_allow=frozenset({"read_file"}),
    )

    with pytest.raises(PermissionEscalationError) as wider:
        parent.tighten(scope_id="child", permission_mode="full_access")
    assert wider.value.code == "permission_escalation"
    assert wider.value.field == "permission_mode"

    with pytest.raises(PermissionEscalationError) as extra_tool:
        parent.tighten(scope_id="child", tool_allow=["read_file", "bash"])
    assert extra_tool.value.field == "tool_allow"
    assert extra_tool.value.requested == ["bash"]

    with pytest.raises(PermissionEscalationError):
        parent.tighten(scope_id="child", permission_mode="root_everything")

    with pytest.raises(PermissionEscalationError):
        PermissionScope(scope_id="", permission_mode="full_access")


def test_denials_accumulate_and_deny_wins_over_allow() -> None:
    parent = PermissionScope(
        scope_id="parent", permission_mode="full_access",
        tool_allow=frozenset({"read_file", "bash"}), tool_deny=frozenset({"local_process"}),
    )
    child = parent.tighten(scope_id="child", tool_allow=["read_file", "bash"], tool_deny=["bash"])

    assert child.tool_deny == frozenset({"local_process", "bash"})
    assert child.allows("bash") is False
    assert child.allows("read_file") is True
    assert is_subset(child, parent) is True


# -- worktree bindings: per-child, never the user's repo --


def test_worktree_binding_removes_only_its_own_directory(
    repo: Path, worktree_base: Path,
) -> None:
    binding = WorktreeBinding.create(repo=str(repo), name="child", base=worktree_base)
    path = Path(binding.path)

    assert path.is_dir()
    assert binding.created is True
    assert binding.bound is True

    assert binding.release() is True
    assert not path.exists()
    assert (repo / "README.md").read_text(encoding="utf-8") == "user repository\n"
    assert repo.is_dir()

    # Idempotent: the second release reports nothing was removed.
    assert binding.release() is False
    assert binding.forget()["bound"] is False


def test_adopted_bindings_are_forgotten_never_deleted(
    repo: Path, worktree_base: Path,
) -> None:
    directory = worktree_base / "preexisting"
    directory.mkdir(parents=True)
    (directory / "keep.txt").write_text("keep\n", encoding="utf-8")

    binding = WorktreeBinding.adopt(repo=str(repo), path=str(directory), base=worktree_base)
    assert binding.created is False
    assert binding.release() is False
    assert (directory / "keep.txt").is_file()
    assert binding.bound is False


def test_worktree_binding_refuses_the_repository_root_and_outside_base(
    repo: Path, worktree_base: Path, tmp_path: Path,
) -> None:
    with pytest.raises(WorktreeBindingError):
        WorktreeBinding(repo=str(repo), path=str(repo), base=str(worktree_base), created=False)

    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(WorktreeBindingError):
        WorktreeBinding(repo=str(repo), path=str(outside), base=str(worktree_base), created=True)


def test_child_worktree_aliasing_the_parent_is_refused(
    repo: Path, worktree_base: Path,
) -> None:
    parent_binding = WorktreeBinding.create(repo=str(repo), name="parent", base=worktree_base)
    parent = PermissionScope(scope_id="parent", worktree=parent_binding)

    with pytest.raises(WorktreeBindingError):
        parent.tighten(scope_id="child", worktree=parent_binding)

    child_binding = WorktreeBinding.create(repo=str(repo), name="child", base=worktree_base)
    child = parent.tighten(scope_id="child", worktree=child_binding)
    assert is_subset(child, parent) is True
    assert child.worktree is not None and child.worktree.path != parent_binding.path


# -- in-process transports --


async def test_in_process_fork_seeds_child_and_aggregates_result() -> None:
    runner = RecordingRunner()
    provider = InProcessForkProvider(runner, seed_prefix=lambda request: ("parent: hello",))
    parent = PermissionScope(
        scope_id="parent-scope", permission_mode="ask_writes",
        tool_allow=frozenset({"read_file"}),
    )
    child = parent.tighten(scope_id="child-scope", permission_mode="ask_writes")

    handle = await provider.create(_request(scope=child, cwd=None))
    result = await handle.wait()

    assert result.status == "completed"
    assert result.output == "child done"
    assert result.session_id == "sess-42"
    assert [event.kind for event in result.events] == [EVENT_PROGRESS, EVENT_RESULT]
    call = runner.calls[0]
    options = call["atlas_options"]
    assert call["goal"] == "Do the work"
    assert options["permission_mode"] == "ask_writes"
    assert options["permission_scope_id"] == "child-scope"
    assert options["parent_scope_id"] == "parent-scope"
    assert options["tool_allow"] == ["read_file"]
    assert options["depth"] == 1
    assert options["subagent_fork_context"] is True
    assert options["parent_context_prefix"] == ["parent: hello"]
    assert handle.poll() == 0
    await handle.dispose()


async def test_in_process_message_reaches_the_steer_queue() -> None:
    runner = RecordingRunner()
    provider = InProcessSpawnProvider(runner)
    handle = await provider.create(_request())

    await handle.message("please include numbers")
    result = await handle.wait()

    assert result.status == "completed"
    assert runner.observed == ["please include numbers"]
    await handle.dispose()


async def test_in_process_cancel_returns_cancelled_and_dispose_is_idempotent(
    repo: Path, worktree_base: Path,
) -> None:
    runner = RecordingRunner(delay=30)
    provider = InProcessSpawnProvider(runner)
    binding = WorktreeBinding.create(repo=str(repo), name="child", base=worktree_base)
    scope = PermissionScope(scope_id="parent").tighten(scope_id="child", worktree=binding)

    handle = await provider.create(_request(scope=scope))
    await _until(lambda: bool(runner.calls))
    await handle.cancel("user stop")
    result = await handle.wait()

    assert result.status == "cancelled"
    assert result.cancelled is True
    assert handle.poll() == 0

    await handle.dispose()
    await handle.dispose()
    assert handle.disposed is True
    assert binding.bound is False
    assert not Path(binding.path).exists()
    assert (repo / "README.md").is_file()
    with pytest.raises(SubagentLifecycleError):
        await handle.message("too late")


async def test_in_process_provider_without_runner_refuses_to_start() -> None:
    with pytest.raises(ProviderUnavailableError):
        await InProcessSpawnProvider(None).create(_request())
    with pytest.raises(ProviderUnavailableError):
        await SdkProvider(None).create(_request())


async def test_kernel_manager_splits_fork_and_spawn_over_one_executor() -> None:
    runner = RecordingRunner()
    manager = SubagentManager(runner)
    registry = SubagentRegistry()

    registered = register_subagent_providers(registry, manager)

    assert registered == ("in-process-fork", "in-process-spawn")
    assert registry.require("in-process-fork").capabilities.fork_context is True
    assert registry.require("in-process-spawn").capabilities.fork_context is False

    handle = await registry.create("in-process-fork", _request(subtask_id="kernel-1"))
    result = await handle.wait()

    assert result.status == "completed"
    assert result.output == "child done"
    assert runner.calls[0]["atlas_options"]["subagent_provider"] == "in-process-fork"
    assert runner.calls[0]["atlas_options"]["depth"] == 1
    await handle.dispose()
    assert registry.live_count == 1  # dispose does not silently drop tracking

    assert await registry.dispose_all() == 1
    assert registry.live_count == 0
    assert handle.poll() == 0


# -- external CLI transports (real subprocesses) --


async def test_claude_code_stream_is_normalized_and_process_is_reaped(
    stub_argv, tmp_path: Path,
) -> None:
    async with ExternalCliProcess(
        provider_id="claude-code", wire_profile="claude-code",
        argv=stub_argv("claude-stream"), subtask_id="cli-1", cwd=str(tmp_path),
    ) as handle:
        result = await handle.wait()

        assert result.status == "completed"
        assert result.output == "final answer"
        assert result.exit_code == 0
        kinds = [event.kind for event in result.events]
        assert kinds == [EVENT_PROGRESS, EVENT_ASSISTANT_TEXT, EVENT_TOOL_CALL, EVENT_RESULT]
        tool_call = next(e for e in result.events if e.kind == EVENT_TOOL_CALL)
        assert tool_call.data["name"] == "local_file"
        assert tool_call.data["call_id"] == "call-1"
        result_event = next(e for e in result.events if e.kind == EVENT_RESULT)
        assert result_event.data["usage"] == {"input_tokens": 3, "output_tokens": 5}
        assert handle.poll() == 0
        assert handle.process is not None and handle.process.returncode == 0

    # Leaving the context disposed the handle: the child is gone, not orphaned.
    assert handle.disposed is True
    assert handle.returncode == 0
    assert handle.poll() == 0


@pytest.mark.parametrize(
    ("provider", "mode", "output", "expected_kinds"),
    [
        (CodexProvider(), "codex-stream", "codex says",
         [EVENT_PROGRESS, EVENT_TOOL_CALL, EVENT_ASSISTANT_TEXT, EVENT_RESULT]),
        (AcpProvider(), "acp-stream", "acp says",
         [EVENT_ASSISTANT_TEXT, EVENT_TOOL_CALL, EVENT_RESULT]),
    ],
)
async def test_codex_and_acp_dialects_normalize_to_the_same_model(
    provider, mode: str, output: str, expected_kinds: list[str], stub_argv,
) -> None:
    handle = await provider.create(_request(subtask_id=f"cli-{mode}", argv=stub_argv(mode)))
    try:
        result = await handle.wait()
        assert result.status == "completed"
        assert result.output == output
        assert [event.kind for event in result.events] == expected_kinds
    finally:
        await handle.dispose()
    assert handle.poll() == 0


async def test_external_cli_cancel_mid_stream_reaps_the_process(
    stub_argv, tmp_path: Path,
) -> None:
    handle = await ExternalCliProcess(
        provider_id="claude-code", wire_profile="claude-code",
        argv=stub_argv("slow"), subtask_id="cli-slow", cwd=str(tmp_path), grace_s=2.0,
    ).start()

    await _until(lambda: any(e.kind == EVENT_ASSISTANT_TEXT for e in handle.events))
    assert handle.poll() is None

    await handle.cancel("test stop")
    result = await handle.wait()

    assert result.status == "cancelled"
    assert result.cancelled is True
    assert handle.returncode is not None
    assert handle.poll() is not None
    assert handle.events[0].text == "partial"

    await handle.dispose()
    assert handle.returncode is not None


async def test_external_cli_error_frame_fails_with_a_diagnostic(stub_argv) -> None:
    handle = await ExternalCliProcess(
        provider_id="claude-code", wire_profile="claude-code",
        argv=stub_argv("error"), subtask_id="cli-error",
    ).start()
    try:
        result = await handle.wait()
        assert result.status == "failed"
        assert result.error == "model exploded"
        assert result.exit_code == 3
        assert [event.kind for event in result.events] == [EVENT_ERROR]
    finally:
        await handle.dispose()
    assert handle.poll() == 3


async def test_external_cli_noise_becomes_progress_not_a_crash(stub_argv) -> None:
    handle = await ExternalCliProcess(
        provider_id="claude-code", wire_profile="claude-code",
        argv=stub_argv("noise"), subtask_id="cli-noise",
    ).start()
    try:
        result = await handle.wait()
        assert result.status == "completed"
        assert result.output == "after noise"
        kinds = [event.kind for event in result.events]
        assert kinds == [EVENT_PROGRESS, EVENT_RESULT]
        assert "not a json banner" in result.events[0].text
    finally:
        await handle.dispose()


async def test_external_cli_message_round_trips_through_stdin(stub_argv) -> None:
    handle = await ExternalCliProcess(
        provider_id="claude-code", wire_profile="claude-code",
        argv=stub_argv("echo"), subtask_id="cli-echo",
    ).start()
    try:
        await handle.message("hello")
        await handle.message("world")
        await handle.message("exit")
        result = await handle.wait()

        assert result.status == "completed"
        assert result.output == "echo done"
        echoed = [event.text for event in result.events if event.kind == EVENT_ASSISTANT_TEXT]
        assert echoed == ["echo:hello", "echo:world"]
    finally:
        await handle.dispose()


async def test_external_cli_timeout_cancels_and_still_reaps(stub_argv) -> None:
    handle = await ExternalCliProcess(
        provider_id="claude-code", wire_profile="claude-code",
        argv=stub_argv("slow"), subtask_id="cli-timeout", timeout_s=0.3, grace_s=1.0,
    ).start()
    try:
        result = await handle.wait()
        assert result.status == "cancelled"
        assert "timed out" in (result.error or "")
        assert handle.returncode is not None
    finally:
        await handle.dispose()
    assert handle.poll() is not None


async def test_external_cli_dispose_releases_the_worktree_but_not_the_repo(
    repo: Path, worktree_base: Path, stub_argv,
) -> None:
    binding = WorktreeBinding.create(repo=str(repo), name="cli-child", base=worktree_base)
    scope = PermissionScope(scope_id="parent").tighten(scope_id="child", worktree=binding)
    handle = await ExternalCliProcess(
        provider_id="claude-code", wire_profile="claude-code",
        argv=stub_argv("claude-stream"), subtask_id="cli-worktree",
        cwd=binding.path, worktree=binding, scope_id=scope.scope_id,
    ).start()
    try:
        result = await handle.wait()
        assert result.status == "completed"
        assert result.scope_id == "child"
        assert scope.parent_scope_id == "parent"
    finally:
        await handle.dispose()

    assert not Path(binding.path).exists()
    assert (repo / "README.md").read_text(encoding="utf-8") == "user repository\n"
    assert binding.bound is False


async def test_registry_dispose_all_leaves_no_orphan_processes(stub_argv) -> None:
    registry = SubagentRegistry()
    registry.register(ClaudeCodeProvider().spec())
    first = await registry.create("claude-code", _request(
        subtask_id="live-1", argv=stub_argv("slow"),
    ))
    second = await registry.create("claude-code", _request(
        subtask_id="live-2", argv=stub_argv("slow"),
    ))
    assert registry.live_count == 2
    assert first.poll() is None and second.poll() is None

    assert await registry.dispose_all() == 2

    assert registry.live_count == 0
    assert registry.active_handles() == ()
    for handle in (first, second):
        assert handle.disposed is True
        assert handle.returncode is not None
        assert handle.poll() is not None


# -- team: deterministic broadcast, claims, dispatch, round trip --


def test_broadcast_delivery_is_sorted_and_hash_seed_independent(store: TeamStore) -> None:
    """The bug: delivery order came from a ``set`` and varied with the hash seed.

    Forty members are supplied in *reverse* order, so a passing assertion cannot
    come from insertion or storage order: the only way to match is the
    documented ascending-name contract. The sha256 literal makes the observed
    sequence machine-comparable across the external PYTHONHASHSEED matrix.
    """
    delivered: list[list[str]] = []

    class RecordingMailbox:
        def send_nowait(self, sender: str, recipient: str, content: str) -> None:
            delivered.append([sender, recipient, content])

    members = [f"m{index:02d}" for index in range(40, 0, -1)]
    coordinator = TeamCoordinator(store=store, mailbox=RecordingMailbox())
    team = coordinator.create_team(
        "Broadcast", members=members, team_id=BROADCAST_TEAM_ID,
    )

    coordinator.send_message(team["team_id"], "m01", to_member="all", body="go")

    expected = [
        [f"m01@{BROADCAST_TEAM_ID}", f"{name}@{BROADCAST_TEAM_ID}", "go"]
        for name in sorted(members)
    ]
    assert delivered == expected
    digest = hashlib.sha256(json.dumps(delivered).encode("utf-8")).hexdigest()
    assert digest == BROADCAST_DIGEST
    assert delivered[0][1] == f"m01@{BROADCAST_TEAM_ID}"
    assert delivered[-1][1] == f"m40@{BROADCAST_TEAM_ID}"


def test_direct_message_delivers_to_one_recipient(store: TeamStore) -> None:
    delivered: list[tuple[str, str, str]] = []

    class RecordingMailbox:
        def send_nowait(self, sender: str, recipient: str, content: str) -> None:
            delivered.append((sender, recipient, content))

    coordinator = TeamCoordinator(store=store, mailbox=RecordingMailbox())
    team = coordinator.create_team("Pair", members=["zulu", "alpha"])
    coordinator.send_message(team["team_id"], "zulu", to_member="alpha", body="hi")

    assert delivered == [(f"zulu@{team['team_id']}", f"alpha@{team['team_id']}", "hi")]


def test_claim_is_idempotent_per_owner_and_rejects_other_owners(store: TeamStore) -> None:
    coordinator = TeamCoordinator(store=store)
    team = coordinator.create_team("Claims", members=["alpha", "beta"])
    task = coordinator.upsert_task(team["team_id"], "Work", task_id="t1")

    claimed = coordinator.claim_task(team["team_id"], task["task_id"], "alpha")
    replay = coordinator.claim_task(team["team_id"], task["task_id"], "alpha")

    assert replay["task_id"] == claimed["task_id"]
    assert replay["status"] == "in_progress"
    assert replay["owner"] == "alpha"

    with pytest.raises(TeamConflictError) as conflict:
        coordinator.claim_task(team["team_id"], task["task_id"], "beta")
    assert conflict.value.code == "task_not_claimable"

    # A row created with an owner already assigned is still claimable by it.
    assigned = coordinator.upsert_task(team["team_id"], "Assigned", owner="beta", task_id="t2")
    claimed_assigned = coordinator.claim_task(team["team_id"], assigned["task_id"], "beta")
    assert claimed_assigned["status"] == "in_progress"
    assert claimed_assigned["owner"] == "beta"


async def test_dependencies_gate_claim_and_dispatch(store: TeamStore) -> None:
    calls: list[str] = []

    async def runner(team: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
        calls.append(task["task_id"])
        return {"result": {"summary": "done"}, "artifacts": []}

    coordinator = TeamCoordinator(store=store, runner=runner)
    team = coordinator.create_team("Deps", members=["worker"])
    first = coordinator.upsert_task(team["team_id"], "First", task_id="t1")
    second = coordinator.upsert_task(
        team["team_id"], "Second", task_id="t2", depends_on=[first["task_id"]],
    )

    with pytest.raises(TeamConflictError) as blocked_claim:
        coordinator.claim_task(team["team_id"], second["task_id"], "worker")
    assert blocked_claim.value.code == "task_blocked"

    with pytest.raises(TeamConflictError) as blocked_dispatch:
        coordinator.dispatch_task(team["team_id"], second["task_id"], "worker")
    assert blocked_dispatch.value.code == "task_blocked"

    snapshot = coordinator.status(team["team_id"])
    assert snapshot["ready"] == [first["task_id"]]
    assert snapshot["blocked"] == [second["task_id"]]
    assert coordinator.task_view(team["team_id"], second["task_id"])["ready"] is False

    coordinator.claim_task(team["team_id"], first["task_id"], "worker")
    coordinator.complete_task(team["team_id"], first["task_id"], owner="worker")

    dispatched = coordinator.dispatch_next_ready(team["team_id"], "worker")
    assert dispatched["task_id"] == second["task_id"]
    await coordinator.wait_background(timeout=5.0)

    assert calls == [second["task_id"]]
    row = coordinator.store.get_task(second["task_id"])
    assert row is not None and row["status"] == "completed"


async def test_dispatch_next_ready_takes_the_oldest_ready_task(store: TeamStore) -> None:
    async def runner(team: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
        return {"result": "ok", "artifacts": []}

    coordinator = TeamCoordinator(store=store, runner=runner)
    team = coordinator.create_team("Order", members=["worker"])
    coordinator.upsert_task(team["team_id"], "Old", task_id="t1")
    coordinator.upsert_task(team["team_id"], "New", task_id="t2")

    assert coordinator.dispatch_next_ready(team["team_id"], "worker")["task_id"] == "t1"
    await coordinator.wait_background(timeout=5.0)
    assert coordinator.dispatch_next_ready(team["team_id"], "worker")["task_id"] == "t2"
    await coordinator.wait_background(timeout=5.0)

    with pytest.raises(TeamConflictError) as empty:
        coordinator.dispatch_next_ready(team["team_id"], "worker")
    assert empty.value.code == "no_ready_task"


async def test_dispatch_round_trip_updates_board_and_emits_events(store: TeamStore) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    calls: list[tuple[str, str, str]] = []

    async def fake_model_runner(team: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
        # A model-backed runner (no network): assert it sees a claimed row.
        calls.append((team["team_id"], task["task_id"], str(task["owner"])))
        assert task["status"] == "in_progress"
        return {"result": {"summary": "report written"}, "artifacts": ["out/report.md"]}

    coordinator = TeamCoordinator(
        store=store,
        runner=fake_model_runner,
        emitter=lambda event, data: events.append((event, data)),
    )
    team = coordinator.create_team("Round trip", members=["writer"])
    task = coordinator.upsert_task(team["team_id"], "Write the report", task_id="t1")

    acknowledgement = coordinator.dispatch_task(team["team_id"], task["task_id"], "writer")
    assert acknowledgement["status"] == "dispatched"
    assert coordinator.status(team["team_id"])["dispatched"] == [task["task_id"]]

    await coordinator.wait_background(timeout=5.0)

    assert calls == [(team["team_id"], "t1", "writer")]
    row = coordinator.store.get_task("t1")
    assert row is not None
    assert row["status"] == "completed"
    assert row["result"] == {"summary": "report written"}
    assert row["artifacts"] == ["out/report.md"]

    snapshot = coordinator.status(team["team_id"])
    assert snapshot["counts"]["completed"] == 1
    assert snapshot["dispatched"] == []

    actions = [data["action"] for event, data in events if event == "team.updated"]
    assert actions[-2:] == ["task_claimed", "task_completed"]
    final = events[-1][1]
    assert final["team_id"] == team["team_id"]
    assert final["task_id"] == "t1"
    assert final["task_status"] == "completed"


async def test_dispatch_is_single_flight_and_cancel_releases_the_claim(
    store: TeamStore,
) -> None:
    started = asyncio.Event()
    blocker = asyncio.Event()

    async def slow_runner(team: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
        started.set()
        await blocker.wait()
        return {"result": "never", "artifacts": []}

    coordinator = TeamCoordinator(store=store, runner=slow_runner)
    team = coordinator.create_team("Cancel", members=["worker"])
    task = coordinator.upsert_task(team["team_id"], "Long", task_id="t1")

    coordinator.dispatch_task(team["team_id"], task["task_id"], "worker")
    await asyncio.wait_for(started.wait(), timeout=5)

    with pytest.raises(TeamConflictError) as duplicate:
        coordinator.dispatch_task(team["team_id"], task["task_id"], "worker")
    assert duplicate.value.code == "task_already_dispatched"

    cancelled = await coordinator.cancel_task(team["team_id"], task["task_id"])

    assert cancelled["status"] == "cancelled"
    assert cancelled["task"]["status"] == "pending"
    assert cancelled["task"]["owner"] is None
    assert coordinator.status(team["team_id"])["dispatched"] == []
    assert coordinator.is_task_ready(team["team_id"], task["task_id"]) is True

    # Idempotent: nothing is dispatched now, and the row is unchanged.
    again = await coordinator.cancel_task(team["team_id"], task["task_id"])
    assert again["status"] == "idle"
    blocker.set()


async def test_team_runner_alias_executes_through_the_native_executor(
    store: TeamStore, tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    calls: list[dict[str, Any]] = []

    class FakeExecutor:
        async def _run_atlas_subtask(self, **kwargs: Any) -> dict[str, Any]:
            calls.append(kwargs)
            await kwargs["on_progress"]("step one")
            return {"status": "completed", "result": "done", "session_id": "child-1"}

    assert TeamRunner is TeamAgentRunner
    coordinator = TeamCoordinator(store=store, runner=TeamRunner(FakeExecutor()))
    team = coordinator.create_team("Alias", workspace=str(workspace), members=["worker"])
    task = coordinator.upsert_task(team["team_id"], "Write the report")

    result = await coordinator.run_task(team["team_id"], task["task_id"], "worker")

    assert result["status"] == "completed"
    assert result["result"]["summary"] == "done"
    assert calls[0]["cwd"] == str(workspace)
    assert calls[0]["atlas_options"]["agent_type"] == "team_member"
    assert calls[0]["subtask_id"].startswith("team_")


def test_team_install_seam_is_a_single_coordinator_setter(store: TeamStore) -> None:
    """The duplicated ``set_runner`` was collapsed into one setter."""
    from atlas.team.coordinator import TeamCoordinator as Coordinator

    definitions = [
        name for name, value in vars(Coordinator).items()
        if name == "set_runner" and callable(value)
    ]
    assert definitions == ["set_runner"]

    coordinator = Coordinator(store=store)
    assert coordinator.has_runner is False
    calls: list[str] = []

    async def runner(team: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
        calls.append(task["task_id"])
        return {"result": "ok"}

    coordinator.set_runner(runner)
    assert coordinator.has_runner is True


async def test_rest_surface_exposes_readiness_dispatch_and_cancel(
    store: TeamStore, tmp_path: Path,
) -> None:
    """The three new coordinator capabilities are reachable through the router."""
    from fastapi import HTTPException

    from atlas.api.app_services import AppServices
    from atlas.api.team_router import (
        TeamCreateBody,
        TeamTaskBody,
        TeamTaskClaimBody,
        cancel_team_task,
        create_team,
        dispatch_ready_team_task,
        get_team_task,
        upsert_team_task,
    )

    coordinator = TeamCoordinator(store=store)
    services = AppServices(team_coordinator=coordinator)
    team = await create_team(services, TeamCreateBody(name="router", members=["worker"]))
    team_id = team["team_id"]
    await upsert_team_task(services, team_id, TeamTaskBody(title="task", task_id="t1"))

    view = await get_team_task(services, team_id, "t1")
    assert view["ready"] is True
    assert view["claimable"] is True
    assert view["dispatched"] is False

    # No runner installed: dispatch-ready maps the typed conflict to HTTP 409.
    with pytest.raises(HTTPException) as unconfigured:
        await dispatch_ready_team_task(services, team_id, TeamTaskClaimBody(owner="worker"))
    assert unconfigured.value.status_code == 409

    # An idle task cancels as a no-op rather than an error.
    idle = await cancel_team_task(services, team_id, "t1")
    assert idle["status"] == "idle"

    async def runner(team: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
        return {"result": "done"}

    coordinator.set_runner(runner)
    accepted = await dispatch_ready_team_task(services, team_id, TeamTaskClaimBody(owner="worker"))
    assert accepted == {
        "status": "dispatched", "team_id": team_id, "task_id": "t1", "owner": "worker",
    }
    await coordinator.wait_background(timeout=5.0)

    completed = await get_team_task(services, team_id, "t1")
    assert completed["task"]["status"] == "completed"
    assert completed["task"]["result"] == "done"
