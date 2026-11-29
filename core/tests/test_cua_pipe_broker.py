"""CUA named-pipe broker + lifecycle gate end-to-end tests.

No signed Atlas helper ships with this tree.  These tests prove the full state
machine anyway: a signed archive is installed/started with an injected process,
the lifecycle mints the helper token, the lifecycle-gated host opens an
injectable named-pipe transport, and the token/peer gate accepts exactly one
request.  Without a verified build the host refuses before the transport starts.
"""

from __future__ import annotations

import base64
import hashlib
import json
import struct
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest

from atlas.cua.broker import HelperBroker
from atlas.cua.helper_host import HelperBrokerHost
from atlas.cua.helper_lifecycle import HelperLifecycle, HelperManifest
from atlas.cua.process_tokens import (
    process_token_status,
    set_trusted_process_env_provider,
    trusted_process_env,
    lifecycle_env_provider,
)

pytestmark = pytest.mark.unit


class FakeProcess:
    def __init__(self, pid: int = 6100) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.terminated = False

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def kill(self) -> None:
        self.terminated = True
        self.returncode = 137

    def wait(self, timeout: float | None = None) -> int | None:
        return self.returncode if self.returncode is not None else 0


class FakePipeConnection:
    """In-memory stand-in for one connected named-pipe instance."""

    def __init__(self, payload: dict[str, Any], *, client_pid: int) -> None:
        self._buffer = _frame(payload)
        self._client_pid = client_pid
        self.sent: list[bytes] = []
        self.closed = False

    def recv(self, size: int) -> bytes:
        chunk = self._buffer[:size]
        self._buffer = self._buffer[size:]
        return chunk

    def sendall(self, data: bytes) -> None:
        self.sent.append(bytes(data))

    def client_pid(self) -> int:
        return self._client_pid

    def close(self) -> None:
        self.closed = True


class FakePipeTransport:
    """Injectable transport: the server uses the real framing/peer gate."""

    def __init__(self) -> None:
        self._queue: list[FakePipeConnection] = []
        self._condition = threading.Condition()
        self._stop = False
        self.started = 0
        self.stopped = 0
        self.pipe_name = r"\\.\pipe\atlas-cua-test"

    @property
    def running(self) -> bool:
        return self.started > 0 and not self._stop

    def start(self) -> None:
        self.started += 1
        self._stop = False

    def put(self, connection: FakePipeConnection) -> None:
        with self._condition:
            self._queue.append(connection)
            self._condition.notify_all()

    def accept(self, timeout: float | None = None) -> FakePipeConnection | None:
        with self._condition:
            self._condition.wait_for(lambda: bool(self._queue) or self._stop, timeout=timeout or 0.5)
            if self._stop or not self._queue:
                return None
            return self._queue.pop(0)

    def stop(self) -> None:
        self._stop = True
        self.stopped += 1
        with self._condition:
            self._condition.notify_all()

    def status(self) -> dict[str, Any]:
        return {"transport": "named-pipe", "pipe": self.pipe_name,
                "running": self.running, "connections": self.started}


def _frame(payload: dict[str, Any]) -> bytes:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return struct.pack(">I", len(body)) + body


def _decode_frame(data: bytes) -> dict[str, Any]:
    (length,) = struct.unpack(">I", data[:4])
    return json.loads(data[4:4 + length].decode("utf-8"))


def _signed_archive(tmp_path: Path) -> tuple[Path, HelperManifest]:
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    archive = tmp_path / "helper.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("helper.exe", b"fake-helper-binary")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    private = Ed25519PrivateKey.generate()
    public_pem = private.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    signature = base64.b64encode(private.sign(archive.read_bytes())).decode("ascii")
    return archive, HelperManifest(
        version="1.0.0",
        archive_sha256=digest,
        executable="helper.exe",
        public_key=public_pem,
        signature=signature,
        health={},
    )


def _started_lifecycle(tmp_path: Path) -> tuple[HelperLifecycle, dict[str, str]]:
    archive, manifest = _signed_archive(tmp_path)
    captured: dict[str, str] = {}

    def spawn(_command: list[str], *, cwd: str, env: dict[str, str]) -> FakeProcess:
        captured.update(env)
        return FakeProcess()

    lifecycle = HelperLifecycle(
        tmp_path / "helper",
        archive_root=tmp_path,
        process_table=lambda: [],
        spawn=spawn,
        broker=HelperBroker(b"pipe-test-secret".ljust(32, b"!")),
        launcher_pid=42,
        health_probe=lambda process, spec: True,
    )
    lifecycle.install(archive, manifest=manifest)
    ensured = lifecycle.ensure()
    assert ensured["healthy"] is True
    return lifecycle, captured


def _wait_for_response(connection: FakePipeConnection, timeout: float = 3.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if connection.sent:
            return _decode_frame(connection.sent[0])
        time.sleep(0.01)
    raise AssertionError("named-pipe broker did not answer")


def test_named_pipe_broker_verifies_lifecycle_token_peer_and_rejects_replay(
    tmp_path: Path,
) -> None:
    lifecycle, captured = _started_lifecycle(tmp_path)
    transport = FakePipeTransport()
    seen: list[dict[str, Any]] = []

    def handler(request: dict[str, Any], peer: Any) -> dict[str, Any]:
        seen.append({"peer": peer, "payload": request.get("payload")})
        return {"ok": True, "action": request.get("payload", {}).get("action")}

    host = HelperBrokerHost(
        lifecycle,
        transport="named-pipe",
        handler=handler,
        pipe_transport_factory=lambda: transport,
        parent_of={7777: 42},
    )
    token = captured["ATLAS_CUA_HELPER_BROKER_TOKEN"]
    request = {"token": token, "payload": {"action": "click"}}
    first = FakePipeConnection(request, client_pid=7777)
    transport.put(first)
    status = host.start()
    assert status["ok"] is True
    assert status["transport_preference"] == "named-pipe"
    response = _wait_for_response(first)
    assert response == {"ok": True, "action": "click"}
    assert seen and seen[0]["peer"].pid == 7777
    assert seen[0]["peer"].launcher_identity == captured[
        "ATLAS_CUA_HELPER_BROKER_LAUNCHER_IDENTITY"
    ]

    # The same one-time token on a second pipe connection is a replay.
    replay = FakePipeConnection(request, client_pid=7777)
    transport.put(replay)
    replay_response = _wait_for_response(replay)
    assert replay_response["ok"] is False
    assert replay_response["code"] == "CUA_BROKER_REPLAY"

    # A token-less or foreign-pid request never reaches the handler.
    missing = FakePipeConnection({"payload": {}}, client_pid=7777)
    transport.put(missing)
    assert _wait_for_response(missing)["code"] == "CUA_BROKER_UNAUTHORIZED"
    foreign = FakePipeConnection(
        {"token": lifecycle.broker.mint(
            helper_id="atlas-cua-helper", launcher_pid=42,
            launcher_identity=captured["ATLAS_CUA_HELPER_BROKER_LAUNCHER_IDENTITY"],
        ).token, "payload": {"action": "escape"}},
        client_pid=9999,
    )
    transport.put(foreign)
    assert _wait_for_response(foreign)["code"] == "CUA_BROKER_UNAUTHORIZED"
    assert len(seen) == 1

    stopped = host.stop()
    assert stopped["running"] is False
    assert transport.stopped == 1


def test_lifecycle_gate_refuses_named_pipe_without_a_verified_helper(tmp_path: Path) -> None:
    transport = FakePipeTransport()
    lifecycle = HelperLifecycle(
        tmp_path / "helper", process_table=lambda: [], spawn=lambda **_: FakeProcess(),
    )
    host = HelperBrokerHost(
        lifecycle, transport="named-pipe", pipe_transport_factory=lambda: transport,
    )
    status = host.status()
    assert status["ok"] is False
    assert status["gate"]["available"] is False
    assert status["gate"]["installed"] is False
    with pytest.raises(Exception) as error:
        host.start()
    assert getattr(error.value, "code", "") == "CUA_BROKER_UNAVAILABLE"
    assert transport.started == 0


def test_unverified_helper_cannot_reach_the_pipe_server(tmp_path: Path) -> None:
    archive, manifest = _signed_archive(tmp_path)
    lifecycle = HelperLifecycle(
        tmp_path / "helper", archive_root=tmp_path,
        process_table=lambda: [], spawn=lambda **_: FakeProcess(), launcher_pid=42,
    )
    # Rebuild the same archive without a signature: install succeeds, ensure refuses.
    unsigned = tmp_path / "unsigned.zip"
    with zipfile.ZipFile(unsigned, "w") as handle:
        handle.writestr("helper.exe", b"fake-helper-binary")
    lifecycle.install(unsigned, manifest={
        "version": "2.0.0",
        "archive_sha256": hashlib.sha256(unsigned.read_bytes()).hexdigest(),
        "executable": "helper.exe",
    })
    transport = FakePipeTransport()
    host = HelperBrokerHost(
        lifecycle, transport="named-pipe", pipe_transport_factory=lambda: transport,
    )
    with pytest.raises(Exception) as error:
        host.start()
    assert getattr(error.value, "code", "") == "CUA_BROKER_UNAVAILABLE"
    assert error.value.details["gate"]["verified"] is False
    assert transport.started == 0
    assert archive.is_file() and manifest.version == "1.0.0"


def test_trusted_process_token_env_is_gated_and_verifiable(tmp_path: Path) -> None:
    lifecycle, captured = _started_lifecycle(tmp_path)
    env = lifecycle.trusted_process_env("node_repl")
    assert env["ATLAS_CUA_HELPER_BROKER_TOKEN"].startswith("v1.")
    assert env["ATLAS_CUA_HELPER_BROKER_TOKEN"] != captured["ATLAS_CUA_HELPER_BROKER_TOKEN"]
    assert env["ATLAS_CUA_HELPER_BROKER_LAUNCHER_PID"] == "42"
    assert env["ATLAS_CUA_HELPER_BROKER_LAUNCHER_IDENTITY"].startswith(
        "atlas-cua-helper@1.0.0:sha256:"
    )
    # A fresh token is minted per injection; both are accepted once each.
    from atlas.cua.broker import BrokerPeer

    peer = BrokerPeer(
        pid=7777, launcher_pid=42,
        launcher_identity=env["ATLAS_CUA_HELPER_BROKER_LAUNCHER_IDENTITY"],
        launcher_verified=True, in_launcher_tree=True, helper_id="atlas-cua-helper",
    )
    verified = lifecycle.broker.verify(
        env["ATLAS_CUA_HELPER_BROKER_TOKEN"], helper_id="atlas-cua-helper", peer=peer,
    )
    assert verified.nonce
    with pytest.raises(Exception) as bad_role:
        lifecycle.trusted_process_env("shell")
    assert getattr(bad_role.value, "code", "") == "CUA_BROKER_UNAUTHORIZED"
    lifecycle.stop()
    with pytest.raises(Exception):
        lifecycle.trusted_process_env("node_repl")


def test_process_env_provider_fails_closed_without_registration(tmp_path: Path) -> None:
    set_trusted_process_env_provider(None)
    assert trusted_process_env("node_repl") == {}
    assert process_token_status()["provider_attached"] is False

    lifecycle, _captured = _started_lifecycle(tmp_path)
    set_trusted_process_env_provider(lifecycle_env_provider(lifecycle))
    try:
        injected = trusted_process_env("node_repl")
        assert injected["ATLAS_CUA_HELPER_BROKER_TOKEN"].startswith("v1.")
        assert injected["ATLAS_CUA_TRUSTED_PROCESS_ROLE"] == "node_repl"
        with pytest.raises(Exception):
            trusted_process_env("untrusted-shell")
    finally:
        set_trusted_process_env_provider(None)

def test_node_repl_child_env_gets_the_trusted_helper_token(tmp_path: Path, monkeypatch) -> None:
    import atlas.tools.node_repl as node_repl_module
    from atlas.tools.node_repl import NodeReplManager

    monkeypatch.setattr(
        node_repl_module, "_scrubbed_env",
        lambda max_output_bytes: {"BASE": "1", "ATLAS_CUA_HELPER_BROKER_TOKEN": "stale"},
    )
    lifecycle, _captured = _started_lifecycle(tmp_path)
    set_trusted_process_env_provider(lifecycle_env_provider(lifecycle))
    try:
        manager = NodeReplManager(workspace_root=tmp_path)
        env = manager._build_env()
        assert env["BASE"] == "1"
        assert env["ATLAS_CUA_HELPER_BROKER_TOKEN"].startswith("v1.")
        assert env["ATLAS_CUA_HELPER_BROKER_TOKEN"] != "stale"
        assert env["ATLAS_CUA_HELPER_BROKER_LAUNCHER_PID"] == "42"
        assert env["ATLAS_CUA_TRUSTED_PROCESS_ROLE"] == "node_repl"
    finally:
        set_trusted_process_env_provider(None)
