"""PACK-44: launcher security, CLI contracts and headless one-shot semantics.

Covers the four surfaces this package owns:

* the three source launchers (``start-atlas.bat``, ``scripts/atlas-update.mjs``,
  ``scripts/Atlas.vbs``) stay free of default remote debugging and destructive
  git operations;
* ``atlas --help`` exposes exactly one live dispatch per command path;
* ``atlas doctor`` reports real environment / port / dependency / sandbox data
  through a versioned JSON contract;
* ``atlas plugins reload`` hits the running backend over loopback (and fails
  non-zero instead of faking a reload), ``atlas desktop`` never selects the CLI
  as the desktop, and ``atlas run`` / ``--profile`` keep the DSH headless exit
  code contract (0 success, 1 failed, 2 usage, 3 approval, 130 cancelled).

The CLI tests use real loopback HTTP/WebSocket servers and, for the exit-code
contract, real ``python -m atlas.cli`` subprocesses. Every case is a unit test:
the collaborators are fakes/local servers, not the shipped runtime.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import platform
import re
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

import click
import pytest
from click.testing import CliRunner
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute

import atlas.cli as cli

REPO_ROOT = Path(__file__).resolve().parents[2]
CORE_ROOT = REPO_ROOT / "core"
UPDATE_SCRIPT = REPO_ROOT / "scripts" / "atlas-update.mjs"
START_SCRIPT = REPO_ROOT / "start-atlas.bat"
VBS_SCRIPT = REPO_ROOT / "scripts" / "Atlas.vbs"


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(autouse=True)
def _loopback_never_uses_a_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.lower().endswith("_proxy"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


def _invoke(args: list[str], *, input_text: str | None = None):
    return CliRunner().invoke(cli.main, args, input=input_text, catch_exceptions=False)


def _subprocess_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    """A hermetic child environment: temp home/data roots, no host credentials."""
    home = tmp_path / "home"
    data = tmp_path / "data"
    hermes = tmp_path / "hermes"
    for path in (home, data, hermes):
        path.mkdir(parents=True, exist_ok=True)
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        lower = key.lower()
        if lower.endswith("_proxy"):
            continue
        if key.startswith(("ATLAS_", "HERMES_")) or lower in {"pythonpath"}:
            continue
        env[key] = value
    paths = [str(CORE_ROOT)]
    existing = os.environ.get("PYTHONPATH")
    if existing:
        paths.append(existing)
    env.update({
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(home / "appdata"),
        "LOCALAPPDATA": str(home / "localappdata"),
        "ATLAS_DATA_DIR": str(data),
        "HERMES_HOME": str(hermes),
        "ATLAS_SCHEDULER_ENABLED": "false",
        "ATLAS_API_TOKEN": "pack44-token",
        "NO_PROXY": "127.0.0.1,localhost",
        "PYTHONPATH": os.pathsep.join(paths),
        "PYTHONIOENCODING": "utf-8",
        "HERMES_TEST_MODE": "1",
    })
    env.update(extra)
    return env


def _run_subprocess(env: dict[str, str], *args: str, timeout: float = 180.0,
                    cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "atlas.cli", *args],
        env=env, cwd=str(cwd or CORE_ROOT), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _walk_command_paths(command: click.Command, prefix: tuple[str, ...] = ()):
    for name, sub in sorted(command.commands.items()):
        path = (*prefix, name)
        yield path, sub
        if isinstance(sub, click.Group):
            yield from _walk_command_paths(sub, path)


# ---------------------------------------------------------------------------
# A. Launcher security / version posture (static source assertions)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_start_atlas_bat_probes_python_311_and_reuses_an_existing_venv():
    source = START_SCRIPT.read_text(encoding="utf-8")
    normalized = source.replace("/", "\\")
    assert "-3.11" in source, "the py launcher probe must start at Python 3.11"
    assert "sys.version_info[:2] >= (3, 11)" in source
    assert '.venv\\Scripts\\python.exe' in normalized
    assert "if exist \"core\\.venv\\Scripts\\python.exe\" goto :venv_ready" in normalized
    assert "3.14" not in source, "no interpreter version may be hardcoded"


@pytest.mark.unit
def test_start_atlas_bat_has_no_default_debug_endpoint():
    source = START_SCRIPT.read_text(encoding="utf-8").lower()
    assert "--remote-debugging-port" not in source
    assert "--remote-allow-origins" not in source
    assert "9335" not in source
    assert "electron" not in source or "atlas-update.mjs" in source


@pytest.mark.unit
def test_atlas_update_mjs_only_enables_cdp_from_an_explicit_valid_port():
    source = UPDATE_SCRIPT.read_text(encoding="utf-8")
    assert "9335" not in source
    assert not re.search(r"remote-allow-origins", source, re.IGNORECASE)
    assert "function debugPortFromEnv()" in source
    assert "ATLAS_DEBUG_PORT" in source
    assert "ATLAS_DEV_DEBUG_PORT" in source, "the documented development alias must stay wired"
    assert "parsed >= 1024" in source and "parsed <= 65535" in source
    launch = source[source.index("function launch()"): source.index("// The desktop must become visible")]
    guard_at = launch.index("if (debugPort !== null)")
    push_at = launch.index("electronArgs.push(`--remote-debugging-port=")
    assert 0 <= guard_at < push_at, "the debug flag must be pushed only inside the explicit-port guard"
    assert "allow-origins" not in launch[push_at:launch.index("}", push_at)].lower()


@pytest.mark.unit
def test_atlas_update_mjs_never_destructively_discards_local_changes():
    source = UPDATE_SCRIPT.read_text(encoding="utf-8")
    assert "'--hard'" not in source
    for destructive in ("reset", "checkout", "clean"):
        assert not re.search(rf"sh\(\s*'git'\s*,\s*\[[^\]]*'{destructive}'", source), destructive
    restore = source[source.index("function restoreAutoStash()"):source.index("function pull()")]
    assert "throw new Error(" in restore, "a conflicted auto-stash must abort the update"
    assert "git stash list" in restore, "the local changes must remain discoverable in the stash"
    assert "sh('git', ['stash', 'push'" in source
    assert "sh('git', ['stash', 'pop'" in source


@pytest.mark.unit
def test_atlas_vbs_delegates_without_any_debug_arguments():
    source = VBS_SCRIPT.read_text(encoding="utf-8").lower()
    assert "atlas-update.mjs" in source
    assert "--launch-only" in source
    assert "--remote-debugging-port" not in source
    assert "--remote-allow-origins" not in source
    assert "9335" not in source


@pytest.mark.unit
def test_all_three_launchers_share_one_safe_default_posture():
    sources = {
        "start-atlas.bat": START_SCRIPT.read_text(encoding="utf-8"),
        "atlas-update.mjs": UPDATE_SCRIPT.read_text(encoding="utf-8"),
        "Atlas.vbs": VBS_SCRIPT.read_text(encoding="utf-8"),
    }
    for name, source in sources.items():
        assert "9335" not in source, name
        assert not re.search(r"remote-allow-origins", source, re.IGNORECASE), name
        if name != "start-atlas.bat":
            assert "--remote-debugging-port" not in source or "debugPort !== null" in source, name


# ---------------------------------------------------------------------------
# B1. --help surface: complete, live, no accidental duplicate dispatch
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_help_exposes_the_full_command_tree_once():
    paths = [path for path, _ in _walk_command_paths(cli.main)]
    assert len(paths) == 84, f"command surface changed unexpectedly: {paths}"
    assert {("office", "recalculate"), ("office", "render-images")} <= set(paths)
    assert len(set(paths)) == len(paths)
    top = {path[0] for path in paths if len(path) == 1}
    assert {
        "acp", "app-server", "chat", "desktop", "doctor", "exec", "plugins",
        "run", "serve", "app-server", "version",
    } <= top

    by_identity: dict[int, list[str]] = {}
    for name, command in cli.main.commands.items():
        by_identity.setdefault(id(command), []).append(name)
    aliases = [sorted(names) for names in by_identity.values() if len(names) > 1]
    # `gui` is the one documented compatibility alias; anything else would be an
    # accidental second registration of the same subcommand callback.
    assert aliases == [["desktop", "gui"]]


@pytest.mark.unit
def test_every_registered_command_has_a_live_help_page():
    runner = CliRunner()
    failures: list[str] = []
    for path, _command in _walk_command_paths(cli.main):
        result = runner.invoke(cli.main, [*path, "--help"])
        if result.exit_code != 0 or "Usage:" not in result.output:
            failures.append(f"{' '.join(path)}: rc={result.exit_code} out={result.output[:200]!r}")
    assert not failures, "\n".join(failures)


# ---------------------------------------------------------------------------
# B2. doctor: live environment / ports / dependencies / sandbox + JSON contract
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_doctor_environment_check_reports_live_values():
    detail = cli._check_environment()
    assert detail["python_version"] == platform.python_version()
    assert detail["python_executable"] == sys.executable
    assert detail["platform"] == platform.platform()
    assert detail["python_supported"] == (sys.version_info[:2] >= (3, 11))
    assert detail["ok"] is detail["python_supported"]
    assert detail["requires_python"] == ">=3.11"
    assert detail["cwd"] == str(Path.cwd())


@pytest.mark.unit
def test_doctor_dependency_check_reads_real_installed_versions():
    detail = cli._check_dependencies()
    assert detail["ok"] is True
    assert detail["missing"] == [] and detail["outdated"] == []
    assert detail["packages"]["click"] == importlib.metadata.version("click")
    assert detail["packages"]["websockets"] == importlib.metadata.version("websockets")
    assert set(detail["packages"]) == {name for name, _ in cli._CLI_DISTRIBUTIONS}


@pytest.mark.unit
def test_doctor_port_check_probes_a_real_free_socket(monkeypatch: pytest.MonkeyPatch):
    port = _free_port()
    monkeypatch.delenv("ATLAS_PORT", raising=False)
    monkeypatch.setattr(
        "atlas.config.get_config",
        lambda: SimpleNamespace(server_host="127.0.0.1", server_port=port),
    )
    detail = cli._check_ports()
    assert detail["port"] == port and detail["host"] == "127.0.0.1"
    assert detail["listening"] is False and detail["bindable"] is True
    assert detail["ok"] is True and detail["foreign_pids"] == []


@pytest.mark.unit
def test_doctor_port_check_fails_only_for_a_foreign_listener(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("ATLAS_PORT", raising=False)
    monkeypatch.setattr(
        "atlas.config.get_config",
        lambda: SimpleNamespace(server_host="127.0.0.1", server_port=43117),
    )
    occupied = {
        "host": "127.0.0.1", "port": 43117, "listening": True, "bindable": False,
        "bind_error": "in use", "pids": [4242], "atlas_pids": [],
    }
    monkeypatch.setattr("atlas.port_guard.probe", lambda *_args, **_kwargs: dict(occupied))
    foreign = cli._check_ports()
    assert foreign["ok"] is False and foreign["foreign_pids"] == [4242]
    assert "43117" in foreign["detail"]

    atlas_owned = dict(occupied, atlas_pids=[4242])
    monkeypatch.setattr("atlas.port_guard.probe", lambda *_args, **_kwargs: dict(atlas_owned))
    assert cli._check_ports()["ok"] is True


@pytest.mark.unit
def test_doctor_sandbox_check_reports_the_real_host_capability():
    from atlas.windows_job_sandbox import sandbox_capabilities

    detail = cli._check_sandbox()
    caps = sandbox_capabilities()
    assert detail["job_object"] == caps
    assert detail["acl_module_importable"] is True
    expected_ok = bool(caps.get("available")) or bool(detail["docker_executable"]) or os.name != "nt"
    assert detail["ok"] is expected_ok


@pytest.mark.unit
def test_doctor_json_contract_is_versioned_and_covers_every_section(monkeypatch: pytest.MonkeyPatch):
    for name in list(cli._DOCTOR_CHECKS):
        monkeypatch.setitem(cli._DOCTOR_CHECKS, name, lambda name=name: {"ok": True, "probe": name})
    result = _invoke(["doctor", "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["schema_version"] == 1
    assert report["type"] == "doctor" and report["ok"] is True
    assert set(report["checks"]) == {
        "config", "environment", "ports", "dependencies", "sandbox", "sessions", "models", "mcp",
    }
    assert all(report["checks"][name]["probe"] == name for name in report["checks"])


@pytest.mark.unit
def test_doctor_single_check_selection_returns_only_that_section(monkeypatch: pytest.MonkeyPatch):
    for name in list(cli._DOCTOR_CHECKS):
        monkeypatch.setitem(cli._DOCTOR_CHECKS, name, lambda name=name: {"ok": True, "probe": name})
    result = _invoke(["doctor", "ports", "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert list(report["checks"]) == ["ports"]
    assert report["checks"]["ports"]["probe"] == "ports"


# ---------------------------------------------------------------------------
# B3. plugins reload: real HTTP against a running backend, fail-closed otherwise
# ---------------------------------------------------------------------------


class _PluginBackend:
    """A real loopback HTTP server standing in for the running Atlas backend."""

    def __init__(self, *, status: int = 200, payload: dict[str, Any] | None = None) -> None:
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server naming
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                outer.requests.append((self.command, self.path, dict(self.headers)))
                body = json.dumps(payload or {}).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: Any) -> None:  # silence test noise
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "_PluginBackend":
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@pytest.mark.unit
def test_plugins_reload_hits_the_running_backend_api(monkeypatch: pytest.MonkeyPatch):
    with _PluginBackend(payload={
        "loaded": {"skills": ["a", "b"], "commands": ["c"], "hooks": 2},
        "capabilities_removed": 3, "hooks_cleared": 1,
    }) as backend:
        monkeypatch.setenv("ATLAS_PORT", str(backend.port))
        result = _invoke(["plugins", "reload", "demo"])
        assert result.exit_code == 0, result.output
        assert "已请求运行中的后端重载 demo" in result.stdout
        assert "技能 2" in result.stdout and "旧 Hook 1 个" in result.stdout
        assert [(method, path) for method, path, _headers in backend.requests] == [
            ("POST", "/api/plugins/demo/reload"),
        ]
        headers = {key.lower(): value for key, value in backend.requests[0][2].items()}
        assert headers.get("x-atlas-api-token") == os.environ.get("ATLAS_API_TOKEN")


@pytest.mark.unit
def test_plugins_reload_without_a_backend_exits_nonzero_without_fake_success(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("ATLAS_PORT", str(_free_port()))
    result = _invoke(["plugins", "reload", "demo"])
    assert result.exit_code != 0
    assert "后端未运行或不可达" in result.output
    assert "已请求运行中的后端重载" not in result.output


@pytest.mark.unit
def test_plugins_reload_propagates_backend_rejection(monkeypatch: pytest.MonkeyPatch):
    with _PluginBackend(status=500, payload={"detail": "plugin has no runtime"}) as backend:
        monkeypatch.setenv("ATLAS_PORT", str(backend.port))
        result = _invoke(["plugins", "reload", "broken"])
    assert result.exit_code != 0
    assert "后端拒绝重载插件" in result.output and "plugin has no runtime" in result.output


@pytest.mark.unit
def test_plugins_reload_subprocess_really_round_trips_over_loopback(tmp_path: Path):
    with _PluginBackend(payload={
        "loaded": {"skills": ["s"], "commands": [], "hooks": 0},
        "capabilities_removed": 0, "hooks_cleared": 0,
    }) as backend:
        env = _subprocess_env(tmp_path, ATLAS_PORT=str(backend.port))
        proc = _run_subprocess(env, "plugins", "reload", "wire")
        assert backend.requests, "the subprocess never reached the backend"
        assert backend.requests[0][:2] == ("POST", "/api/plugins/wire/reload")
        headers = {key.lower(): value for key, value in backend.requests[0][2].items()}
        assert headers.get("x-atlas-api-token") == "pack44-token"
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "已请求运行中的后端重载 wire" in proc.stdout


@pytest.mark.unit
def test_plugins_reload_subprocess_unreachable_exits_nonzero(tmp_path: Path):
    env = _subprocess_env(tmp_path, ATLAS_PORT=str(_free_port()))
    proc = _run_subprocess(env, "plugins", "reload", "wire")
    assert proc.returncode != 0
    assert "后端未运行或不可达" in proc.stderr
    assert "已请求运行中的后端重载" not in proc.stdout


# ---------------------------------------------------------------------------
# B4. desktop: never select the CLI launcher itself
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_desktop_selector_skips_the_cli_and_returns_the_real_desktop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    scripts = tmp_path / "Scripts"
    programs = tmp_path / "Programs" / "Atlas"
    scripts.mkdir(parents=True)
    programs.mkdir(parents=True)
    cli_exe = scripts / "atlas.exe"
    desktop_exe = programs / "Atlas.exe"
    cli_exe.write_bytes(b"cli")
    desktop_exe.write_bytes(b"desktop")
    monkeypatch.setattr(cli, "_cli_launcher_paths", lambda: {cli_exe.resolve()})
    assert cli._select_desktop_executable([cli_exe, desktop_exe]) == desktop_exe.resolve()


@pytest.mark.unit
def test_desktop_selector_returns_none_when_every_candidate_is_the_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    cli_exe = tmp_path / "atlas.exe"
    cli_exe.write_bytes(b"cli")
    monkeypatch.setattr(cli, "_cli_launcher_paths", lambda: {cli_exe.resolve()})
    assert cli._select_desktop_executable([cli_exe]) is None
    assert cli._select_desktop_executable([tmp_path / "missing.exe"]) is None


@pytest.mark.unit
def test_cli_detection_recognizes_console_scripts_from_other_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    # A system-wide /usr/bin/atlas (or pipx shim) is the same entry point but
    # sits outside this interpreter's Scripts directory, so location matching
    # alone would let `atlas desktop` re-run the CLI.
    monkeypatch.setattr(cli, "_cli_launcher_paths", lambda: set())
    console_script = tmp_path / "atlas"
    console_script.write_text(
        "#!/usr/bin/env python3\nfrom atlas.cli import cli_main\ncli_main()\n",
        encoding="utf-8",
    )
    assert cli._is_cli_itself(console_script) is True
    assert cli._select_desktop_executable([console_script]) is None

    desktop_wrapper = tmp_path / "atlas-desktop"
    desktop_wrapper.write_text('#!/bin/sh\nexec /opt/Atlas/atlas "$@"\n', encoding="utf-8")
    assert cli._is_cli_itself(desktop_wrapper) is False

    packaged = tmp_path / "Atlas.exe"
    packaged.write_bytes(b"MZ" + b"\x00" * 256)
    assert cli._is_cli_itself(packaged) is False


@pytest.mark.unit
def test_desktop_fallback_paths_cover_windows_and_linux(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "pf"))
    windows = cli._fallback_desktop_paths("Windows")
    assert windows == [
        tmp_path / "local" / "Programs" / "Atlas" / "Atlas.exe",
        tmp_path / "pf" / "Atlas" / "Atlas.exe",
    ]
    linux = cli._fallback_desktop_paths("Linux")
    assert linux == [Path("/usr/bin/atlas"), Path("/opt/Atlas/atlas"), Path("/opt/atlas/atlas")]
    mac = cli._fallback_desktop_paths("Darwin")
    assert mac[0] == Path("/Applications/Atlas.app/Contents/MacOS/Atlas")


@pytest.mark.unit
def test_desktop_command_excludes_the_cli_and_launches_the_desktop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    desktop = tmp_path / "Atlas.exe"
    desktop.write_bytes(b"desktop")
    calls: list[tuple[list[str], dict[str, Any]]] = []
    monkeypatch.setattr(cli, "_desktop_dev_command", lambda _root: None)
    monkeypatch.setattr(cli, "_packaged_desktop_executable", lambda: desktop)
    monkeypatch.setattr(cli.subprocess, "Popen", lambda command, **options: calls.append((command, options)))
    result = _invoke(["desktop"])
    assert result.exit_code == 0, result.output
    assert calls and calls[0][0] == [str(desktop)]


@pytest.mark.unit
def test_desktop_command_still_reports_a_missing_app(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(cli, "_desktop_dev_command", lambda _root: None)
    monkeypatch.setattr(cli, "_packaged_desktop_executable", lambda: None)
    result = _invoke(["desktop"])
    assert result.exit_code != 0
    assert "无法启动 Atlas 桌面端" in result.output


# ---------------------------------------------------------------------------
# B5. Headless run: fake Runtime Event Protocol backend
# ---------------------------------------------------------------------------

Responder = Callable[["FakeHeadlessBackend", Any, dict[str, Any]], Awaitable[None]]


def _event(ws_event: str, data: dict[str, Any] | None = None) -> str:
    return json.dumps({"type": "agent_event", "event": ws_event, "data": data or {}},
                      ensure_ascii=False)


async def _send(ws: Any, ws_event: str, data: dict[str, Any] | None = None) -> None:
    await ws.send_text(_event(ws_event, data))


async def _receive(ws: Any) -> dict[str, Any]:
    return json.loads(await ws.receive_text())


async def _respond_success(backend: "FakeHeadlessBackend", ws: Any, start: dict[str, Any]) -> None:
    await _send(ws, "run.started", {"run_id": start.get("run_id")})
    await _send(ws, "message.delta", {"content": "hello "})
    await _send(ws, "message.delta", {"content": "world"})
    await _send(ws, "message.completed", {"content": "hello world"})
    await _send(ws, "run.completed", {
        "usage": {"input_tokens": 3, "output_tokens": 2, "request_count": 1},
        "changes": {"files": 0, "additions": 0, "deletions": 0},
    })


async def _respond_failed(backend: "FakeHeadlessBackend", ws: Any, start: dict[str, Any]) -> None:
    await _send(ws, "run.started", {"run_id": start.get("run_id")})
    await _send(ws, "run.failed", {"detail": "provider exploded"})


async def _respond_cancelled(backend: "FakeHeadlessBackend", ws: Any, start: dict[str, Any]) -> None:
    await _send(ws, "run.started", {"run_id": start.get("run_id")})
    await _send(ws, "run.cancelled", {"reason": "user_cancelled"})


async def _respond_approval_then_cancel(backend: "FakeHeadlessBackend", ws: Any,
                                        start: dict[str, Any]) -> None:
    await _send(ws, "approval.required", {"tool": "write_file", "approval_id": "approval-1"})
    backend.client_frames.append(await _receive(ws))
    await _send(ws, "run.cancelled", {"reason": "user_cancelled"})


async def _respond_usage_then_wait_for_cancel(backend: "FakeHeadlessBackend", ws: Any,
                                              start: dict[str, Any]) -> None:
    await _send(ws, "run.usage", {"request_id": "req-1", "input_tokens": 1, "output_tokens": 1})
    backend.client_frames.append(await _receive(ws))
    await _send(ws, "run.cancelled", {"reason": "user_cancelled"})


_RESPONDERS: dict[str, Responder] = {
    "completed": _respond_success,
    "failed": _respond_failed,
    "cancelled": _respond_cancelled,
}


class FakeHeadlessBackend:
    """A real loopback HTTP + WebSocket server speaking the runtime protocol."""

    def __init__(self, responder: Responder | None = None) -> None:
        self.responder: Responder = responder or _respond_success
        self.port = _free_port()
        self.start_messages: list[dict[str, Any]] = []
        self.client_frames: list[dict[str, Any]] = []
        self.http_requests: list[tuple[str, str]] = []
        self._server: Any = None
        self._thread: threading.Thread | None = None
        self.app = Starlette(routes=[
            Route("/api/conversations", self._create_conversation, methods=["POST"]),
            WebSocketRoute("/ws/chat", self._chat),
        ])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "FakeHeadlessBackend":
        import uvicorn

        config = uvicorn.Config(
            self.app, host="127.0.0.1", port=self.port, log_level="error",
            lifespan="off", ws="websockets",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True,
                                        name="pack44-fake-backend")
        self._thread.start()
        deadline = time.monotonic() + 15
        while not self._server.started:
            if self._thread is not None and not self._thread.is_alive():
                raise RuntimeError("fake headless backend thread exited during startup")
            if time.monotonic() > deadline:
                self.stop()
                raise RuntimeError("fake headless backend did not start in 15s")
            time.sleep(0.02)
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)

    async def _create_conversation(self, _request: Any) -> JSONResponse:
        self.http_requests.append(("POST", "/api/conversations"))
        return JSONResponse({"id": "conv-pack44"})

    async def _chat(self, websocket: Any) -> None:
        await websocket.accept()
        try:
            raw = await websocket.receive_text()
        except Exception:  # the CLI closed before sending anything
            return
        message = json.loads(raw)
        self.start_messages.append(message)
        await self.responder(self, websocket, message)


@pytest.fixture
def headless_backend():
    backend = FakeHeadlessBackend().start()
    try:
        yield backend
    finally:
        backend.stop()


def _run_args(backend: FakeHeadlessBackend, tmp_path: Path, *extra: str,
              output_format: str = "stream-json") -> list[str]:
    return [
        "run", "-p", "say hello", "--workspace", str(tmp_path),
        "--server", backend.base_url, "--output-format", output_format, *extra,
    ]


@pytest.mark.unit
def test_run_stream_json_success_exits_zero_with_summary_contract(
    headless_backend: FakeHeadlessBackend, tmp_path: Path,
):
    result = _invoke(_run_args(headless_backend, tmp_path))
    assert result.exit_code == 0, result.stderr
    lines = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    envelopes = [item for item in lines if item.get("type") == "agent_event"]
    summaries = [item for item in lines if item.get("type") == "summary"]
    assert envelopes and summaries and lines[-1] == summaries[-1]
    summary = summaries[0]
    assert summary["result"] == "completed"
    assert summary["conversation_id"] == "conv-pack44"
    assert summary["stop_reason"] == "completed"
    assert summary["usage"]["input_tokens"] == 3
    assert summary["message"] == "hello world"
    assert {"run_id", "elapsed_seconds", "changes", "approvals_denied",
            "trust_denied", "plan_denied"} <= set(summary)

    start = headless_backend.start_messages[0]
    assert start["type"] == "run.start" and start["content"] == "say hello"
    assert start["conversation_id"] == "conv-pack44"
    assert start["workspace"] == str(tmp_path)


@pytest.mark.unit
def test_run_json_output_is_exactly_one_summary_object(
    headless_backend: FakeHeadlessBackend, tmp_path: Path,
):
    result = _invoke([
        "run", "-p", "say hello", "--workspace", str(tmp_path),
        "--server", headless_backend.base_url, "--output-format", "json",
    ])
    assert result.exit_code == 0, result.stderr
    decoder = json.JSONDecoder()
    summary, offset = decoder.raw_decode(result.stdout)
    assert result.stdout[offset:].strip() == "", "stdout must contain exactly one JSON object"
    assert summary["type"] == "summary" and summary["result"] == "completed"


@pytest.mark.unit
def test_run_text_output_streams_the_final_message(
    headless_backend: FakeHeadlessBackend, tmp_path: Path,
):
    result = _invoke([
        "run", "-p", "say hello", "--workspace", str(tmp_path),
        "--server", headless_backend.base_url, "--output-format", "text",
    ])
    assert result.exit_code == 0, result.stderr
    assert "hello world" in result.stdout
    assert "result=completed" in result.stdout


@pytest.mark.unit
def test_run_failure_exits_one_and_reports_json_error(
    headless_backend: FakeHeadlessBackend, tmp_path: Path,
):
    headless_backend.responder = _respond_failed
    result = _invoke(_run_args(headless_backend, tmp_path, output_format="json"))
    assert result.exit_code == cli.EXIT_RUN_FAILED == 1
    summary = json.loads(result.stdout)
    assert summary["result"] == "failed" and summary["detail"] == "provider exploded"
    error = json.loads(result.stderr.strip().splitlines()[-1])
    assert error == {"type": "error", "scope": "run", "detail": "provider exploded"}


@pytest.mark.unit
def test_run_cancellation_exits_130_distinct_from_failure(
    headless_backend: FakeHeadlessBackend, tmp_path: Path,
):
    headless_backend.responder = _respond_cancelled
    result = _invoke(_run_args(headless_backend, tmp_path, output_format="json"))
    assert result.exit_code == cli.EXIT_CANCELLED == 130
    assert result.exit_code not in (cli.EXIT_OK, cli.EXIT_RUN_FAILED, cli.EXIT_USAGE)
    summary = json.loads(result.stdout)
    assert summary["result"] == "cancelled" and summary["stop_reason"] == "cancelled"
    assert json.loads(result.stderr.strip().splitlines()[-1])["detail"] == "run was cancelled"


@pytest.mark.unit
def test_run_approval_needed_exits_three_and_sends_a_real_deny(
    headless_backend: FakeHeadlessBackend, tmp_path: Path,
):
    headless_backend.responder = _respond_approval_then_cancel
    result = _invoke(_run_args(headless_backend, tmp_path))
    assert result.exit_code == cli.EXIT_APPROVAL == 3
    assert len(headless_backend.client_frames) == 1
    deny = headless_backend.client_frames[0]
    assert deny["type"] == "approval.response"
    assert deny["event_id"] == "approval-1" and deny["choice"] == "deny"
    summary = [json.loads(line) for line in result.stdout.splitlines()
               if line.strip() and json.loads(line).get("type") == "summary"][-1]
    assert summary["approvals_denied"] == 1


@pytest.mark.unit
def test_run_max_turns_cancel_is_a_successful_stop(
    headless_backend: FakeHeadlessBackend, tmp_path: Path,
):
    headless_backend.responder = _respond_usage_then_wait_for_cancel
    result = _invoke(_run_args(headless_backend, tmp_path, "--max-turns", "1"))
    assert result.exit_code == cli.EXIT_OK == 0
    assert headless_backend.client_frames[0]["type"] == "run.cancel"
    summary = [json.loads(line) for line in result.stdout.splitlines()
               if line.strip() and json.loads(line).get("type") == "summary"][-1]
    assert summary["result"] == "cancelled" and summary["stop_reason"] == "max_turns"


@pytest.mark.unit
def test_run_argument_validation_exits_two_before_any_network(
    tmp_path: Path,
):
    cases = [
        ["run"],  # no prompt and empty stdin
        ["run", "-p", "hi", "--workspace", "relative/path"],
        ["run", "-p", "hi", "--workspace", str(tmp_path), "--max-turns", "0"],
        ["run", "-p", "hi", "--workspace", str(tmp_path), "--timeout", "0"],
        ["run", "-p", "hi", "--workspace", str(tmp_path), "--server", "not-a-url"],
        ["run", "-p", "hi", "--workspace", str(tmp_path), "--resume", ""],
        ["run", "-p", "hi", "--workspace", str(tmp_path), "--profile", ""],
    ]
    for args in cases:
        result = _invoke(args, input_text="")
        assert result.exit_code == cli.EXIT_USAGE == 2, (args, result.output, result.stderr)
        assert json.loads(result.stderr.strip().splitlines()[-1])["scope"] == "arguments"


@pytest.mark.unit
def test_run_dash_prompt_reads_stdin(
    headless_backend: FakeHeadlessBackend, tmp_path: Path,
):
    result = _invoke([
        "run", "-p", "-", "--workspace", str(tmp_path),
        "--server", headless_backend.base_url, "--output-format", "json",
    ], input_text="from stdin")
    assert result.exit_code == 0, result.stderr
    assert headless_backend.start_messages[0]["content"] == "from stdin"


@pytest.mark.unit
def test_run_subprocess_exit_codes_are_distinguishable(tmp_path: Path):
    expected = {"completed": 0, "failed": 1, "cancelled": 130}
    for mode, code in expected.items():
        backend = FakeHeadlessBackend(_RESPONDERS[mode]).start()
        try:
            env = _subprocess_env(tmp_path / mode)
            proc = _run_subprocess(
                env, "run", "-p", "hi", "--workspace", str(tmp_path),
                "--server", backend.base_url, "--output-format", "json",
            )
        finally:
            backend.stop()
        assert proc.returncode == code, (mode, proc.stdout[-1000:], proc.stderr[-2000:])
        summary = json.loads(proc.stdout)
        assert summary["type"] == "summary" and summary["result"] == mode


# ---------------------------------------------------------------------------
# B5b. --profile: DSH cmdline profile semantics for the one-shot run
# ---------------------------------------------------------------------------


@pytest.fixture
def plugin_profile_state():
    """Write a temporary profile layer into the real plugin state path."""
    from atlas.config import get_config

    path = get_config().db_path.parent / "plugins" / "state.json"
    previous = path.read_text(encoding="utf-8") if path.is_file() else None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "config_layers": {
            "profile": {"focused": {"library": {"tool_search_mode": "all"}}},
            "bundle": {},
            "patches": {},
        },
    }), encoding="utf-8")
    try:
        yield path
    finally:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(previous, encoding="utf-8")


@pytest.mark.unit
def test_run_profile_applies_the_stored_profile_layer(
    headless_backend: FakeHeadlessBackend, tmp_path: Path, plugin_profile_state: Path,
):
    result = _invoke(_run_args(headless_backend, tmp_path, "--profile", "focused"))
    assert result.exit_code == 0, result.stderr
    start = headless_backend.start_messages[0]
    assert start["config_override"] == {"library": {"tool_search_mode": "all"}}


@pytest.mark.unit
def test_launcher_level_profile_reaches_run(
    headless_backend: FakeHeadlessBackend, tmp_path: Path, plugin_profile_state: Path,
):
    result = _invoke([
        "--profile", "focused", "run", "-p", "say hello", "--workspace", str(tmp_path),
        "--server", headless_backend.base_url, "--output-format", "json",
    ])
    assert result.exit_code == 0, result.stderr
    assert headless_backend.start_messages[0]["config_override"] == {
        "library": {"tool_search_mode": "all"},
    }


@pytest.mark.unit
def test_launcher_level_profile_is_rejected_by_other_commands():
    result = _invoke(["--profile", "focused", "doctor", "--json"])
    assert result.exit_code == cli.EXIT_USAGE == 2
    assert "--profile is only supported by `atlas run`" in result.output


@pytest.mark.unit
def test_run_profile_rejects_empty_unknown_and_credential_layers(
    headless_backend: FakeHeadlessBackend, tmp_path: Path, plugin_profile_state: Path,
):
    empty = _invoke(_run_args(headless_backend, tmp_path, "--profile", " "))
    assert empty.exit_code == cli.EXIT_USAGE
    assert "--profile needs a name" in empty.stderr

    unknown = _invoke(_run_args(headless_backend, tmp_path, "--profile", "missing"))
    assert unknown.exit_code == cli.EXIT_USAGE
    assert "unknown or empty profile" in unknown.stderr

    plugin_profile_state.write_text(json.dumps({
        "config_layers": {"profile": {"leaky": {"models": {"gateway": {"api_key": "sk-x"}}}}},
    }), encoding="utf-8")
    leaky = _invoke(_run_args(headless_backend, tmp_path, "--profile", "leaky"))
    assert leaky.exit_code == cli.EXIT_USAGE
    assert "credentials cannot be passed through config_override" in leaky.stderr
    assert headless_backend.start_messages == [], "no run may start with an invalid profile"


# ---------------------------------------------------------------------------
# B1/B2 real subprocess smoke (kept small; the acceptance harness runs these too)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_help_subprocess_exits_zero_and_names_key_commands(tmp_path: Path):
    proc = _run_subprocess(_subprocess_env(tmp_path), "--help")
    assert proc.returncode == 0, proc.stderr[-2000:]
    for command in ("doctor", "plugins", "run", "desktop", "serve"):
        assert command in proc.stdout


class _FakeModelsServer:
    """Minimal OpenAI-compatible ``/models`` endpoint for doctor's live probe."""

    def __init__(self) -> None:
        outer = self
        self.requests: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server naming
                outer.requests.append(self.path)
                body = json.dumps({"data": [{"id": "fake-model"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def __enter__(self) -> "_FakeModelsServer":
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _write_doctor_config(tmp_path: Path, models_base: str, port: int) -> Path:
    data = tmp_path / "atlas"
    config = data / "config" / "atlas.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        "[models]\n"
        'default="fake-model"\n'
        "[models.gateway]\n"
        f'base_url="{models_base}"\n'
        'api_key="sk-doctor-fake"\n'
        "[[models.custom]]\n"
        'id="fake-model"\n'
        'name="Fake fixture"\n'
        'provider="openai"\n'
        'litellm_model="openai/fake-model"\n'
        "[server]\n"
        'host="127.0.0.1"\n'
        f"port={port}\n"
        "[agent]\n"
        'engine="hermes"\n'
        "verify_before_stop=false\n"
        "[tools]\n"
        "auto_start=[]\n"
        "[tools.servers]\n"
        "[scheduler]\n"
        "enabled=false\n",
        encoding="utf-8",
    )
    return data


@pytest.mark.unit
def test_doctor_subprocess_reports_live_environment_ports_dependencies_sandbox(tmp_path: Path):
    with _FakeModelsServer() as models:
        port = _free_port()
        data = _write_doctor_config(tmp_path, models.base_url, port)
        env = _subprocess_env(tmp_path, ATLAS_DATA_DIR=str(data))
        proc = _run_subprocess(env, "doctor", "--json", timeout=180)
    assert proc.returncode == 0, proc.stderr[-2000:]
    report = json.loads(proc.stdout)
    assert report["schema_version"] == 1 and report["ok"] is True
    checks = report["checks"]
    assert checks["environment"]["python_executable"] == sys.executable
    assert checks["ports"]["port"] == port and checks["ports"]["listening"] is False
    assert checks["dependencies"]["packages"]["click"]
    assert "job_object" in checks["sandbox"]
    assert checks["models"]["http_status"] == 200
    assert "sk-doctor-fake" not in proc.stdout