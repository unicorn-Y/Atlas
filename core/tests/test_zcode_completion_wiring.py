"""Production wiring for the ZCode-parity completion batch.

These tests assert the *product* entry points, not just the helper functions:
the OpenAI-compatible router mounted by ``atlas.server:app``, its live runner,
the formerly-dead estop/moa/side-question routers, and the AST install gate.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.api.openai_compat_production import build_openai_compat_router
from atlas.skills.acquisition import prepare_acquisition
from atlas.skills.security_audit import AuditFinding, AuditResult, AuditVerdict

pytestmark = pytest.mark.unit


class _FakeOrchestrator:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def run(self, message: str, conversation_id: str, **kwargs: Any):
        self.calls.append((message, conversation_id, dict(kwargs)))
        yield {"type": "chunk", "content": "Hello "}
        yield {"type": "chunk", "content": "Atlas"}
        yield {"type": "done"}


class _FakeMemory:
    def __init__(self) -> None:
        self.created: list[str] = []

    async def create_conversation(self, title: str) -> str:
        self.created.append(title)
        return "conv-openai"


SKILL = (
    "---\nname: sample-skill\nversion: 1.2.3\ndescription: A sample skill\n"
    "dependencies: []\n---\nSafe guidance.\n"
)


def _record() -> dict[str, Any]:
    return {
        "provider": "skills.sh",
        "external_id": "owner/repo/sample-skill",
        "name": "sample-skill",
        "source_url": "https://github.com/owner/repo",
        "remote_hash": None,
    }


def test_openai_compatible_router_is_mounted_on_the_server() -> None:
    from atlas.server import app

    try:
        paths = app.openapi().get("paths", {})
    finally:
        # The suite's shared-app pollution guard forbids leaving a built
        # OpenAPI cache behind for later route-table reads.
        app.openapi_schema = None
    assert "/v1/chat/completions" in paths
    assert "/v1/responses" in paths
    assert "/api/estop" in paths
    assert "/api/moa/run" in paths
    assert "/api/conversations/{conversation_id}/side-question" in paths


def test_openai_compatible_runner_runs_the_orchestrator() -> None:
    orchestrator = _FakeOrchestrator()
    memory = _FakeMemory()
    services = AppServices(orchestrator=orchestrator, memory=memory)
    app = FastAPI()
    app.include_router(build_openai_compat_router(services))
    client = TestClient(app)

    response = client.post(
        "/v1/chat/completions",
        json={"model": "atlas", "messages": [{"role": "user", "content": "hi"}]},
    )

    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == "Hello Atlas"
    assert orchestrator.calls and orchestrator.calls[0][0] == "hi"
    assert orchestrator.calls[0][1] == "conv-openai"


def test_openai_compatible_runner_streams_chunks() -> None:
    services = AppServices(orchestrator=_FakeOrchestrator(), memory=_FakeMemory())
    app = FastAPI()
    app.include_router(build_openai_compat_router(services))
    client = TestClient(app)

    response = client.post(
        "/v1/chat/completions",
        json={"model": "atlas", "stream": True,
              "messages": [{"role": "user", "content": "stream please"}]},
    )

    assert response.status_code == 200, response.text
    assert "Hello " in response.text and "Atlas" in response.text
    assert "data: [DONE]" in response.text


def test_skill_install_merges_the_ast_audit_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    def blocked(_root: Any) -> AuditResult:
        return AuditResult(
            AuditVerdict.DANGEROUS,
            (AuditFinding("SKILL.md", 1, "dangerous_call", "critical", "blocked"),),
        )

    monkeypatch.setattr("atlas.skills.security_audit.audit_skill_tree", blocked)
    acquisition = prepare_acquisition(_record(), {"SKILL.md": SKILL})
    assert acquisition.security["result"] == "BLOCK"
    assert "dangerous_call" in acquisition.security["risks"]


def test_skill_install_ast_audit_failure_is_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_root: Any) -> AuditResult:
        raise RuntimeError("audit backend unavailable")

    monkeypatch.setattr("atlas.skills.security_audit.audit_skill_tree", broken)
    acquisition = prepare_acquisition(_record(), {"SKILL.md": SKILL})
    assert acquisition.security["result"] == "BLOCK"
    assert "ast_audit_error" in acquisition.security["risks"]
