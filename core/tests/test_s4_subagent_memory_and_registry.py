"""ATZ-08 coverage for agent memory contracts and notification fencing."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def test_definition_projects_memory_tools_and_validates_mcp() -> None:
    from atlas.agent.definitions import _normalize

    definition = _normalize(
        "reviewer",
        {
            "name": "reviewer", "description": "Review changes", "memory": "project",
            "color": "#4777cc", "tools": ["local_file"],
            "mcp": ["filesystem", {"name": "search", "command": "search-mcp"},
                    {"name": "bad", "password": "secret"}, 42],
        },
        "user", None, True,
    )

    assert definition["memory"] == "project"
    assert definition["memory_namespace"] == "subagent:reviewer:project"
    assert definition["tools"] == ["local_file", "agent_memory_read", "agent_memory_write"]
    assert definition["color"] == "#4777cc"
    assert definition["mcp"] == ["filesystem", {"name": "search", "command": "search-mcp"}]
    assert any("unsupported field" in warning for warning in definition["warnings"])
    assert any("non-empty server reference" in warning for warning in definition["warnings"])


def test_memory_namespace_scopes_and_summary_use_existing_library() -> None:
    from atlas.agent.definitions import _normalize, memory_namespace, memory_summary

    assert memory_namespace("Planner", "user") == "subagent:planner:user"
    assert memory_namespace("Planner", "project") == "subagent:planner:project"
    workspace = Path("C:/repo").resolve()
    local_namespace = memory_namespace("Planner", "local", workspace=workspace)
    assert local_namespace == f"subagent:planner:local:{workspace}"
    assert memory_namespace("Planner", "none") is None
    assert _normalize(
        "planner", {"name": "planner", "description": "Plan", "memory": "local"},
        "workspace", workspace / ".atlas/agents/planner.md", True, workspace=workspace,
    )["memory_namespace"] == local_namespace
    assert _normalize(
        "planner", {"name": "planner", "description": "Plan", "memory": "none"},
        "workspace", None, True, workspace=workspace,
    )["memory_namespace"] is None
    assert memory_summary(object(), "Planner", "none") == ""

    class Library:
        def __init__(self) -> None:
            self.calls = []

        def agent_memory_read(self, agent_id: str, query: str, limit: int):
            self.calls.append((agent_id, query, limit))
            return {"agent_scope": ["prefer concise findings", "use evidence"]}

    library = Library()
    assert memory_summary(library, "Planner", "user") == "prefer concise findings\nuse evidence"
    assert library.calls == [("subagent:planner:user", "", 8)]


def test_permission_scope_preserves_memory_namespace() -> None:
    from atlas.subagents.permissions import PermissionScope

    parent = PermissionScope(scope_id="root", memory_namespace="subagent:reviewer:project")
    child = parent.tighten(scope_id="child", tool_allow=["local_file"])
    assert child.memory_namespace == parent.memory_namespace
    assert child.as_dict()["memory_namespace"] == "subagent:reviewer:project"


def test_process_notification_claims_are_atomic_and_generation_fenced(tmp_path) -> None:
    from atlas.execution.process_registry.registry import ProcessRegistry

    registry = ProcessRegistry(tmp_path / "proc-registry")
    try:
        assert registry.set_notification_generation("job-1", 1)
        with ThreadPoolExecutor(max_workers=12) as pool:
            claims = list(pool.map(
                lambda _: registry.claim_notification("job-1", "completed", 1), range(24),
            ))
        assert sum(claims) == 1
        assert registry.release_notification("job-1", "completed", 1)
        assert registry.claim_notification("job-1", "completed", 1)
        assert registry.set_notification_generation("job-1", 2)
        assert not registry.release_notification("job-1", "completed", 1)
        assert not registry.claim_notification("job-1", "old-event", 1)
        assert registry.claim_notification("job-1", "completed", 2)
        assert not registry.set_notification_generation("job-1", 1)
        assert not registry.claim_notification("job-1", "completed", 1)
    finally:
        registry.close()
