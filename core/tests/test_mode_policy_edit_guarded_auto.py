"""Mode policy semantics for ZCode build/edit/guarded/auto/yolo modes."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from atlas.engine import atlas_policy
from atlas.engine.tool_registry import _active_contexts

pytestmark = pytest.mark.unit


def test_mode_aliases_and_file_edit_classification() -> None:
    assert atlas_policy.normalize_permission_mode("build") == "ask_writes"
    assert atlas_policy.normalize_permission_mode("yolo") == "full_access"
    assert atlas_policy.is_file_edit_call("write_file", {})
    assert atlas_policy.is_file_edit_call("local_file", {"action": "write"})
    assert not atlas_policy.is_file_edit_call("terminal", {"command": "echo hi"})


@pytest.mark.parametrize(
    ("mode", "tool", "arguments", "write", "expected"),
    [
        ("ask_each", "read_file", {}, False, True),
        ("ask_each", "update_plan", {}, False, False),
        ("ask_writes", "read_file", {}, False, False),
        ("ask_writes", "write_file", {"path": "a"}, True, True),
        ("auto_file", "write_file", {"path": "a"}, True, False),
        ("auto_file", "terminal", {"command": "echo hi"}, True, True),
        ("edit", "write_file", {"path": "a"}, True, False),
        ("edit", "terminal", {"command": "echo hi"}, True, True),
        ("guarded", "write_file", {"path": "a"}, True, False),
        ("guarded", "terminal", {"command": "rm -rf build"}, True, True),
        ("auto", "write_file", {"path": "a"}, True, False),
        ("auto", "terminal", {"command": "rm -rf build"}, True, True),
        ("full_access", "terminal", {"command": "rm -rf build"}, True, False),
        ("read_only", "write_file", {"path": "a"}, True, False),
    ],
)
def test_mode_requires_approval(mode, tool, arguments, write, expected) -> None:
    assert atlas_policy.mode_requires_approval(
        mode, tool, arguments, is_write=write, workspace="C:/fixture",
    ) is expected


def test_preset_permission_resolution_accepts_zcode_modes() -> None:
    from atlas.presets.permissions import resolve_effective_permissions

    for mode in ("edit", "guarded", "auto", "build", "yolo"):
        resolved = resolve_effective_permissions(
            None, session_permission_mode=mode,
        )
        assert resolved.permission_mode == mode
    stricter = resolve_effective_permissions(
        None, session_permission_mode="auto", session_read_only=True,
    )
    assert stricter.permission_mode == "read_only"


def _runtime(queue, **overrides):
    values = dict(
        pause_event=asyncio.Event(), cancel_event=asyncio.Event(),
        permission_mode="full_access", mode="act", read_only=False,
        tool_allow=None, tool_deny=[], workspace="C:/fixture", allowed_paths=[],
        event_queue=queue, user_hook_callback=None,
    )
    values.update(overrides)
    values["pause_event"].set()
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_kernel_pre_tool_call_prompts_according_to_mode() -> None:
    queue: asyncio.Queue = asyncio.Queue()
    calls: list[tuple[str, str]] = []

    async def approve(event_id: str, name: str, _args):
        calls.append((event_id, name))
        return "allow"

    runtime = _runtime(
        queue, permission_mode="ask_each", approval_callback=approve,
        atlas_write_checkpoint_created=True,
    )
    agent = SimpleNamespace(_model_facing_tools=lambda: [])
    _active_contexts["mode-policy"] = (agent, runtime, asyncio.get_running_loop())
    try:
        assert await asyncio.to_thread(
            atlas_policy._pre_tool_call, "read_file", {},
            session_id="mode-policy", tool_call_id="read",
        ) is None
        assert calls == [("approval:read", "read_file")]

        runtime.permission_mode = "edit"
        assert await asyncio.to_thread(
            atlas_policy._pre_tool_call, "write_file", {"path": "a.txt"},
            session_id="mode-policy", tool_call_id="edit-write",
        ) is None
        assert calls == [("approval:read", "read_file")]
        assert await asyncio.to_thread(
            atlas_policy._pre_tool_call, "terminal", {"command": "echo hi"},
            session_id="mode-policy", tool_call_id="edit-shell",
        ) is None
        assert calls[-1] == ("approval:edit-shell", "terminal")

        runtime.permission_mode = "guarded"
        assert await asyncio.to_thread(
            atlas_policy._pre_tool_call, "write_file", {"path": "safe.txt"},
            session_id="mode-policy", tool_call_id="guarded-write",
        ) is None
        assert [item[1] for item in calls] == ["read_file", "terminal"]
        assert await asyncio.to_thread(
            atlas_policy._pre_tool_call, "terminal", {"command": "rm -rf build"},
            session_id="mode-policy", tool_call_id="guarded-danger",
        ) is None
        assert calls[-1] == ("approval:guarded-danger", "terminal")
    finally:
        _active_contexts.pop("mode-policy", None)


@pytest.mark.asyncio
async def test_pre_tool_call_block_without_failure_event_for_kernel_path() -> None:
    queue: asyncio.Queue = asyncio.Queue()
    runtime = _runtime(queue, permission_mode="ask_writes", approval_callback=None)
    agent = SimpleNamespace(_model_facing_tools=lambda: [])
    _active_contexts["mode-block"] = (agent, runtime, asyncio.get_running_loop())
    try:
        blocked = await asyncio.to_thread(
            atlas_policy._pre_tool_call, "write_file", {"path": "a.txt"},
            session_id="mode-block", tool_call_id="no-channel",
            emit_failure_event=False,
        )
        assert blocked["action"] == "block"
        assert queue.empty()
    finally:
        _active_contexts.pop("mode-block", None)
