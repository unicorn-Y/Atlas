from __future__ import annotations

import asyncio

import pytest

from atlas.api import remote_tasks_router, wsl_policy_router
from atlas.engine.tools import arg_coercion
from atlas.tools.local_execution import _unique_normalized_edit_match


pytestmark = pytest.mark.unit


def test_managed_workspace_validation_rejects_traversal_and_bad_authority() -> None:
    assert wsl_policy_router.parse_managed_workspace("wsl://Ubuntu/home/me/project") == {
        "kind": "wsl", "authority": "Ubuntu", "path": "/home/me/project",
    }
    assert wsl_policy_router.parse_managed_workspace("docker://atlas-dev/work/repo")["kind"] == "docker"
    for value in ("wsl://Ubuntu/home/../secret", "docker://-bad/work", "ssh://host/path", "docker://x"):
        with pytest.raises(ValueError):
            wsl_policy_router.parse_managed_workspace(value)


def test_managed_workspace_probe_uses_remote_cli_and_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    class Process:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def spawn(*argv, **kwargs):
        calls.append(list(argv))
        return Process()

    monkeypatch.setattr(wsl_policy_router.shutil, "which", lambda _name: "docker.exe")
    monkeypatch.setattr(wsl_policy_router.asyncio, "create_subprocess_exec", spawn)
    result = asyncio.run(wsl_policy_router.probe_managed_workspace("docker://devbox/work/repo"))
    assert result["ok"] is True
    assert calls == [["docker.exe", "exec", "devbox", "test", "-d", "/work/repo"]]

    monkeypatch.setattr(wsl_policy_router.shutil, "which", lambda _name: None)
    with pytest.raises(ConnectionError, match="保持离线"):
        asyncio.run(wsl_policy_router.probe_managed_workspace("wsl://Ubuntu/home/me"))


def test_managed_workspace_probe_rejects_offline_remote(monkeypatch: pytest.MonkeyPatch) -> None:
    class Process:
        returncode = 1

        async def communicate(self):
            return b"", b"container stopped"

    async def spawn(*_argv, **_kwargs):
        return Process()

    monkeypatch.setattr(wsl_policy_router.shutil, "which", lambda _name: "docker")
    monkeypatch.setattr(wsl_policy_router.asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(ConnectionError, match="container stopped"):
        asyncio.run(wsl_policy_router.probe_managed_workspace("docker://devbox/work"))


def test_edit_normalization_returns_only_unique_whitespace_match() -> None:
    text = "before\n    value = 1  \n    result = 2\nafter\n"
    lines, candidate = _unique_normalized_edit_match(text, "value = 1\r\nresult = 2")
    assert lines == [2]
    assert candidate == "    value = 1  \n    result = 2\n"

    repeated = "  target\nother\ntarget  \n"
    lines, candidate = _unique_normalized_edit_match(repeated, "target")
    assert lines == [1, 3]
    assert candidate is None


def test_argument_coercion_accepts_explicit_boolean_words(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(arg_coercion.registry, "get_schema", lambda _name: {
        "parameters": {"properties": {"enabled": {"type": "boolean"}}},
    })
    assert arg_coercion.coerce_tool_args("fake", {"enabled": "yes"})["enabled"] is True
    assert arg_coercion.coerce_tool_args("fake", {"enabled": "off"})["enabled"] is False
    assert arg_coercion.coerce_tool_args("fake", {"enabled": "perhaps"})["enabled"] == "perhaps"


def test_remote_tasks_router_exposes_workspace_probe_route() -> None:
    route = next(route for route in remote_tasks_router.router.routes
                 if getattr(route, "path", "") == "/api/remote-tasks/workspaces/test")
    assert "POST" in route.methods
