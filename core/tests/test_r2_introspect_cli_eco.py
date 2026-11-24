"""R2-4 acceptance: introspection truth, CLI honesty, and peripheral contracts.

Every case pins a failure that was previously green:

* ``services.unbound`` reported ``declared: 0, count: 0`` when no AppServices
  container existed, which read as "nothing unwired".
* ``context.windows`` read ``config.models.custom``; ``AtlasConfig`` has no
  ``models`` attribute, so every real install returned an empty roster.
* ``routes.summary`` counted ``WebSocketRoute`` objects in ``app.routes``, but
  current FastAPI stores includes as opaque ``_IncludedRouter`` wrappers — zero.
* ``atlas desktop`` could resolve to the CLI's own ``atlas.exe`` and "launch"
  the CLI again.
* the SDK's ``resume()`` concatenated narration deltas instead of the final.
* secret reveal accepted a browser Origin with only a local-confirm marker.
* the Windows sandbox handed the child the host's model API keys when
  ``env=None``.
"""

from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas import secrets_store, windows_job_sandbox
from atlas.api import secrets_router
from atlas.introspect import registry
from tests.conftest import API_TOKEN

pytestmark = pytest.mark.unit


@asynccontextmanager
async def _noop_lifespan():
    yield


# ---------------------------------------------------------------------------
# introspect: services / context / routes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_services_unbound_without_a_container_is_unavailable_not_green():
    result = (await registry.query("services", "unbound", services=None))["result"]
    assert result["status"] == "unavailable"
    assert result["declared"] is None, "无容器时不能伪报 declared: 0"
    assert result["count"] == 0
    assert result["error"]


@pytest.mark.asyncio
async def test_context_windows_reads_the_real_raw_models_section():
    """``AtlasConfig.raw["models"]["custom"]`` is the shipped layout."""

    class Config:
        raw = {
            "models": {
                "custom": [
                    {"id": "r2-windowed", "context_window": 123_456, "max_output_tokens": 8192},
                    {"id": "r2-undeclared"},
                ]
            }
        }

    class Services:
        config = Config()

    result = (
        await registry.query("context", "windows", {}, services=Services())
    )["result"]
    rows = {row["id"]: row for row in result["models"]}
    assert set(rows) == {"r2-windowed", "r2-undeclared"}, "真实 config.raw 的模型没有被读到"
    assert rows["r2-windowed"]["context_window"] == 123_456
    assert rows["r2-windowed"]["known"] is True
    assert rows["r2-undeclared"]["known"] is False


@pytest.mark.asyncio
async def test_context_pressure_reads_the_real_session_db_when_no_state_service(monkeypatch):
    """AppServices has no ``state`` field; production must fall back to SessionDB."""
    # The provider does ``from atlas.engine.state.atlas_state import SessionDB``,
    # which resolves through ``sys.modules``. A plain ``import ... as`` can bind a
    # stale parent-package attribute in long shard runs, so patch the module the
    # import machinery actually uses.
    import importlib
    import sys

    state_module = importlib.import_module("atlas.engine.state.atlas_state")

    class FakeSessionDB:
        def __init__(self, read_only=False):
            assert read_only is True, "introspection must not open the DB read-write"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get_session(self, session_id):
            return {
                "session_id": session_id,
                "input_tokens": 190_000,
                "context_window": 200_000,
                "model": "r2-session-model",
            }

    monkeypatch.setattr(state_module, "SessionDB", FakeSessionDB)

    class Services:
        pass  # no .state: the real AppServices shape

    result = (
        await registry.query("context", "pressure", {"session_id": "s1"}, services=Services())
    )["result"]
    assert result["usage_source"] == "session_db"
    assert result["used_tokens"] == 190_000
    assert result["pressure"] == "critical"


@pytest.mark.asyncio
async def test_routes_summary_counts_real_websocket_routes():
    """FastAPI's lazy ``_IncludedRouter`` must be flattened before counting."""
    from atlas.api.app_services import AppServices
    from atlas.api.application import create_app

    app = create_app(lifespan=_noop_lifespan, services=AppServices())
    result = (await registry.query("routes", "summary", {}, app=app))["result"]
    assert result["routes"] > 0, "路由没有被展平，计数仍是假绿"
    assert result["paths"] > 0
    assert result["websockets"] >= 5


# ---------------------------------------------------------------------------
# CLI: do not resolve the CLI itself as the desktop executable
# ---------------------------------------------------------------------------


def test_cli_desktop_does_not_self_match_atlas_exe(tmp_path, monkeypatch):
    from atlas import cli

    scripts = tmp_path / "Scripts"
    scripts.mkdir()
    fake_python = scripts / "python.exe"
    fake_atlas = scripts / "atlas.exe"
    fake_python.write_text("", encoding="utf-8")
    fake_atlas.write_text("", encoding="utf-8")

    monkeypatch.setattr(sys, "executable", str(fake_python))
    monkeypatch.setattr(sys, "argv", [str(fake_atlas)])
    monkeypatch.setattr(cli.os, "name", "nt")
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "no-local-appdata"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "no-program-files"))
    monkeypatch.setenv("ATLAS_DESKTOP_EXECUTABLE", str(fake_atlas))
    monkeypatch.setattr(
        cli.shutil, "which", lambda name: str(fake_atlas) if name.lower() == "atlas" else None
    )

    assert cli._is_cli_itself(fake_atlas) is True
    assert cli._packaged_desktop_executable() is None, "CLI 把自己当成了桌面端"


# ---------------------------------------------------------------------------
# SDK: resume() reads the final event, not the narration deltas
# ---------------------------------------------------------------------------


def test_sdk_resume_prefers_the_final_event(monkeypatch):
    sdk_root = Path(__file__).resolve().parents[2] / "sdk" / "python"
    monkeypatch.syspath_prepend(str(sdk_root))
    import atlas_sdk

    client = atlas_sdk.Atlas("atlas")
    events = [
        {"type": "start", "session_id": "s1"},
        {"type": "text_delta", "text": "先说明一下我要做什么。"},
        {"type": "final", "text": "最终答案"},
    ]

    def fake_stream(prompt, *, cwd=None, output_schema=None, session_id=None):
        assert session_id == "s1"
        yield from events

    monkeypatch.setattr(client, "stream", fake_stream)
    result = client.resume("s1", "继续")
    assert result.text == "最终答案"
    assert result.session_id == "s1"
    assert result.events == events


# ---------------------------------------------------------------------------
# secrets reveal: a browser Origin must prove the API token
# ---------------------------------------------------------------------------


def test_reveal_rejects_browser_origin_with_only_local_confirm(monkeypatch):
    monkeypatch.setattr(secrets_store, "reveal_secret", lambda name: "secret123")
    app = FastAPI()
    app.include_router(secrets_router.router)
    client = TestClient(app, client=("127.0.0.1", 50000))

    dev_origin = client.post(
        "/api/secrets/TEST/reveal",
        headers={"Origin": "http://127.0.0.1:5173", "X-Atlas-Local-Confirm": "true"},
    )
    assert dev_origin.status_code == 403

    null_origin = client.post(
        "/api/secrets/TEST/reveal",
        headers={"Origin": "null", "X-Atlas-Local-Confirm": "true"},
    )
    assert null_origin.status_code == 403

    # The token is still the browser-context proof, and a pure local process
    # (no Origin) may still use the confirmation marker.
    tokened = client.post(
        "/api/secrets/TEST/reveal",
        headers={"Origin": "http://127.0.0.1:5173", "X-Atlas-Api-Token": API_TOKEN},
    )
    assert tokened.status_code == 200
    local_process = client.post(
        "/api/secrets/TEST/reveal", headers={"X-Atlas-Local-Confirm": "true"},
    )
    assert local_process.status_code == 200


# ---------------------------------------------------------------------------
# Windows sandbox: env=None means scrubbed, not "inherit every host key"
# ---------------------------------------------------------------------------


def test_windows_sandbox_env_none_scrubs_host_model_credentials(monkeypatch):
    captured: dict[str, object] = {}

    class FakeProcess:
        returncode = 0

        def __init__(self, argv, **kwargs):
            captured["argv"] = argv
            captured["env"] = kwargs.get("env")

        def communicate(self):
            return b"", b""

        def kill(self):
            return None

    monkeypatch.setattr(windows_job_sandbox.subprocess, "Popen", FakeProcess)
    monkeypatch.setenv("ATLAS_API_KEY", "host-atlas-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "host-openai-secret")
    monkeypatch.setenv("ATLAS_SCRUB_CHILD_ENV", "1")

    result = asyncio.run(
        windows_job_sandbox.run_in_job(
            ["cmd", "/c", "echo"], mode="danger-full-access", env=None, timeout=5,
        )
    )

    assert result.exit_code == 0
    env = captured["env"]
    assert isinstance(env, dict)
    assert "ATLAS_API_KEY" not in env
    assert "OPENAI_API_KEY" not in env
    assert env.get("PATH"), "清洗后仍必须保留 PATH 等宿主基础变量"


def test_acl_sandbox_path_also_receives_the_scrubbed_env(tmp_path, monkeypatch):
    """The ACL backend gets the same ``env=None`` policy, not the raw host env."""
    captured: dict[str, object] = {}

    def fake_acl_job(argv, **kwargs):
        captured["env"] = kwargs["env"]
        return windows_job_sandbox.JobSandboxResult(
            0, "", "", False, False, 1, "workspace-write", True, "fake acl runner",
        )

    monkeypatch.setattr(windows_job_sandbox, "_run_in_acl_job", fake_acl_job)
    monkeypatch.setenv("ATLAS_API_KEY", "host-atlas-secret")
    monkeypatch.setenv("ATLAS_SCRUB_CHILD_ENV", "1")

    asyncio.run(
        windows_job_sandbox.run_in_job(
            ["cmd", "/c", "echo"],
            mode="workspace-write",
            cwd=str(tmp_path),
            workspace_root=str(tmp_path),
            acl_sandbox=True,
            env=None,
        )
    )
    env = captured["env"]
    assert isinstance(env, dict)
    assert "ATLAS_API_KEY" not in env
