"""End-to-end tests for the isolated plugin host: real worker processes, real crashes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psutil
import pytest

import atlas
from atlas.plugins.isolation_host import auth, protocol
from atlas.plugins.isolation_host.errors import (
    CapabilityDenied,
    HostCrashed,
    HostError,
    HostNotRunning,
    HostRestartExhausted,
    HostStartError,
    HostTimeout,
)
from atlas.plugins.isolation_host.manager import PluginHostManager

PLUGIN_SOURCE = """
import os


def echo(payload):
    return {"echo": payload.get("value")}


def boom(payload):
    raise RuntimeError("kaboom")


def die(payload):
    import os
    os._exit(3)


def slow(payload):
    import time
    time.sleep(5)
    return {}


def write(payload):
    with open(payload["path"], "w", encoding="utf-8") as handle:
        handle.write("called")
    return {"written": True}


def noisy(payload):
    print("this print must not corrupt the protocol stream")
    return {"noisy": True}


def unserializable(payload):
    return {"bad": object()}


CAPABILITIES = {
    "echo": echo, "boom": boom, "die": die, "slow": slow, "write": write,
    "noisy": noisy, "unserializable": unserializable,
}
""".strip()

ALL_CAPABILITIES = [
    "echo", "boom", "die", "slow", "write", "noisy", "unserializable",
]


@pytest.fixture
def plugin_package(tmp_path: Path) -> Path:
    package = tmp_path / "probe"
    package.mkdir()
    (package / "plugin.py").write_text(PLUGIN_SOURCE, encoding="utf-8")
    return package


@pytest.fixture
def manager() -> PluginHostManager:
    host = PluginHostManager(start_timeout=30.0, call_timeout=5.0, shutdown_grace=2.0)
    try:
        yield host
    finally:
        host.stop(force=True)


def _core_pythonpath(env: dict[str, str]) -> str:
    core_dir = str(Path(atlas.__file__).resolve().parent.parent)
    existing = env.get("PYTHONPATH", "")
    parts = [part for part in existing.split(os.pathsep) if part]
    if core_dir not in parts:
        parts.insert(0, core_dir)
    return os.pathsep.join(parts)


@pytest.mark.unit
def test_start_ping_and_invoke_roundtrip_with_real_worker(plugin_package, manager):
    handshake = manager.start(
        plugin_package, capabilities=ALL_CAPABILITIES, plugin_name="probe",
    )
    assert handshake["ok"] is True
    assert handshake["protocol"] == protocol.PROTOCOL_VERSION
    assert handshake["plugin"] == "probe"
    assert set(handshake["capabilities"]) == set(ALL_CAPABILITIES)
    assert manager.state == "ready"
    assert manager.capabilities() == sorted(ALL_CAPABILITIES)

    pong = manager.ping()
    assert pong["pong"] is True
    assert pong["protocol"] == protocol.PROTOCOL_VERSION
    assert isinstance(pong["pid"], int)
    # ``manager.pid`` is the Popen pid. In this workspace the venv's python.exe is a
    # launcher that re-execs the base interpreter, so the worker's own ``os.getpid()``
    # can differ; both are real, live process ids.
    assert pong["pid"] > 0
    assert manager.pid is not None and manager.pid > 0
    assert pong["pid"] != os.getpid()
    assert manager.is_alive() is True

    assert manager.call("echo", {"value": "往返值"}) == {"echo": "往返值"}
    with pytest.raises(ValueError):
        manager.call("echo", {"value": object()})
    assert manager.ping()["pong"] is True
    # A plugin ``print()`` lands on stderr; the JSON-RPC stream stays intact.
    assert manager.call("noisy") == {"noisy": True}
    assert manager.ping()["pong"] is True


@pytest.mark.unit
def test_plugin_exception_becomes_remote_error_and_host_survives(plugin_package, manager):
    manager.start(plugin_package, capabilities=["echo", "boom", "unserializable"])
    with pytest.raises(HostError) as info:
        manager.call("boom")
    assert not isinstance(info.value, CapabilityDenied)
    assert "kaboom" in str(info.value)
    assert manager.state == "ready"

    with pytest.raises(HostError) as unserializable:
        manager.call("unserializable")
    assert getattr(unserializable.value, "code", None) == protocol.CAPABILITY_FAILED
    assert manager.state == "ready"
    assert manager.ping()["pong"] is True


@pytest.mark.unit
def test_ungranted_capability_is_denied_without_executing_plugin_code(plugin_package, manager):
    manager.start(plugin_package, capabilities=["echo"])
    side_effect = plugin_package / "denied-side-effect.txt"
    with pytest.raises(CapabilityDenied) as info:
        manager.call("write", {"path": str(side_effect)})
    assert info.value.capability == "write"
    assert not side_effect.exists()
    assert manager.state == "ready"
    assert manager.ping()["pong"] is True


@pytest.mark.unit
def test_worker_crash_is_isolated_and_restart_recovers(plugin_package, manager):
    manager.start(plugin_package, capabilities=["echo", "die"])
    original_pid = manager.pid
    assert original_pid is not None

    with pytest.raises(HostCrashed) as info:
        manager.call("die")
    assert info.value.returncode == 3
    assert manager.state == "crashed"
    assert manager.crashes == 1
    assert manager.is_alive() is False

    restarted = manager.restart()
    assert restarted["ok"] is True
    assert manager.restarts == 1
    assert manager.state == "ready"
    pong = manager.ping()
    assert pong["pong"] is True
    assert pong["pid"] != original_pid


@pytest.mark.unit
def test_call_timeout_kills_the_worker_and_reaps_it(plugin_package):
    host = PluginHostManager(start_timeout=30.0, call_timeout=0.3, shutdown_grace=1.0)
    try:
        host.start(plugin_package, capabilities=["echo", "slow"])
        pid = host.pid
        worker_pid = host.ping()["pid"]
        assert pid is not None
        assert psutil.pid_exists(worker_pid) is True
        started = time.monotonic()
        with pytest.raises(HostTimeout):
            host.call("slow")
        assert time.monotonic() - started < 10.0
        assert host.is_alive() is False
        assert host.state == "dead"
        assert psutil.pid_exists(worker_pid) is False
        with pytest.raises(HostNotRunning):
            host.call("echo", {"value": 1})
    finally:
        host.stop(force=True)


@pytest.mark.unit
def test_wrong_token_exits_unauthorized_before_loading_plugin(plugin_package, tmp_path):
    env = dict(os.environ)
    env["ATLAS_PLUGIN_HOST_TOKEN"] = "worker-expected-token-value"
    env["PYTHONPATH"] = _core_pythonpath(env)
    handshake = protocol.HandshakeRequest(
        token="attacker-supplied-token-value",
        package_dir=str(plugin_package),
        capabilities=(),
    )
    frame = protocol.encode_message(
        protocol.make_request(1, "initialize", handshake.to_dict()),
    )
    completed = subprocess.run(
        [sys.executable, "-m", "atlas.plugins.isolation_host.worker"],
        input=frame,
        capture_output=True,
        env=env,
        cwd=str(tmp_path),
        timeout=15,
    )
    assert completed.returncode == 3
    frames = [
        json.loads(line) for line in completed.stdout.decode("utf-8").splitlines() if line.strip()
    ]
    assert frames, completed.stderr.decode("utf-8", errors="replace")
    assert frames[-1]["error"]["code"] == protocol.HOST_UNAUTHORIZED
    combined = completed.stdout + completed.stderr
    assert b"worker-expected-token-value" not in combined
    assert b"attacker-supplied-token-value" not in combined


@pytest.mark.unit
def test_start_failure_leaves_no_process_and_reports_load_error(plugin_package, manager):
    empty = plugin_package.parent / "empty-package"
    empty.mkdir()
    with pytest.raises(HostStartError) as info:
        manager.start(empty, capabilities=["echo"])
    assert "code -32004" in str(info.value)
    assert manager.state == "dead"
    assert manager.is_alive() is False


@pytest.mark.unit
def test_stop_is_idempotent_and_releases_the_child(plugin_package, manager):
    manager.start(plugin_package, capabilities=["echo"])
    worker_pid = manager.ping()["pid"]
    assert psutil.pid_exists(worker_pid) is True
    assert manager.is_alive() is True
    first = manager.stop()
    assert first["state"] == "stopped"
    assert first["returncode"] == 0
    assert first["crashes"] == 0
    assert manager.is_alive() is False
    assert manager.pid is None
    assert psutil.pid_exists(worker_pid) is False

    second = manager.stop()
    assert second["state"] == "stopped"
    assert second["returncode"] == 0
    with pytest.raises(HostNotRunning):
        manager.call("echo", {"value": 1})


@pytest.mark.unit
def test_concurrent_calls_are_serialized_and_answered(plugin_package, manager):
    manager.start(plugin_package, capabilities=["echo"])
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(manager.call, "echo", {"value": index}) for index in range(4)
        ]
        results = [future.result(timeout=15) for future in futures]
    assert results == [{"echo": index} for index in range(4)]
    assert manager.state == "ready"


@pytest.mark.unit
def test_package_init_entry_is_supported(tmp_path):
    package = tmp_path / "initstyle"
    package.mkdir()
    (package / "__init__.py").write_text(
        "def echo(payload):\n    return {'echo': payload.get('value')}\n\n"
        "CAPABILITIES = {'echo': echo}\n",
        encoding="utf-8",
    )
    host = PluginHostManager(start_timeout=30.0, call_timeout=5.0)
    try:
        assert host.start(package, capabilities=["echo"])["ok"] is True
        assert host.call("echo", {"value": "from-init"}) == {"echo": "from-init"}
    finally:
        host.stop(force=True)


@pytest.mark.unit
def test_call_before_start_reports_not_running():
    host = PluginHostManager()
    with pytest.raises(HostNotRunning):
        host.call("echo", {"value": 1})
    assert host.state == "stopped"
    assert host.pid is None


@pytest.mark.unit
def test_restart_exhaustion_marks_host_dead(plugin_package):
    host = PluginHostManager(
        start_timeout=30.0, call_timeout=5.0, shutdown_grace=1.0, max_restarts=1,
    )
    try:
        host.start(plugin_package, capabilities=["die"])
        with pytest.raises(HostCrashed):
            host.call("die")
        assert host.restart()["ok"] is True
        with pytest.raises(HostCrashed):
            host.call("die")
        with pytest.raises(HostRestartExhausted):
            host.restart()
        assert host.state == "dead"
        assert host.restarts == 1
    finally:
        host.stop(force=True)


@pytest.mark.unit
def test_token_helpers_never_expose_the_token(tmp_path):
    token = auth.generate_token()
    assert len(token) >= 32
    assert auth.constant_time_equal(token, token)
    assert not auth.constant_time_equal(token, token + "x")
    assert not auth.constant_time_equal(token, 42)
    redacted = auth.redact(f"failure while using {token} as the token", token)
    assert token not in redacted
    assert auth.REDACTED in redacted

    directory = tmp_path / "secrets"
    path = auth.TokenFile.write(directory, token)
    assert path.is_file()
    assert auth.TokenFile.read(path) == token
    assert auth.TokenFile.consume(path) == token
    assert path.exists() is False
    assert auth.TokenFile.cleanup(path) is False

    blocked = tmp_path / "not-a-directory"
    blocked.write_text("x", encoding="utf-8")
    with pytest.raises(auth.TokenFileError) as info:
        auth.TokenFile.write(blocked, token)
    assert token not in str(info.value)
