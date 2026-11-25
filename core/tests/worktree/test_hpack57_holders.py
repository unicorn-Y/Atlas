"""HPACK-57 holder gates: a real local TCP control server, real pids and a real drain window.

The gateway is a real child process that binds a loopback socket, writes ``control.json`` and
``gateway.pid``, answers ``identify``/``drain``, and in ``exit`` mode removes its own files and
exits.  Nothing here is mocked; the gate sees an actual socket, actual process table entries and
actual file disappearance.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from atlas.runtime.data_cleanup_holders import (
    GATE_NAMES,
    check_holders,
    identify_control_socket,
    process_create_time,
)

pytestmark = pytest.mark.unit

_SERVER = r'''
import json
import os
import socket
import sys
from pathlib import Path

import psutil

home = Path(sys.argv[1]).resolve()
mode = sys.argv[2]
pid = os.getpid()
start = psutil.Process(pid).create_time()
identity_home = str(home.parent) if mode == "identity-mismatch" else str(home)
served = [str(home)]
if mode == "multi":
    served = [str(home), str(home.parent / "other-profile")]
server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("127.0.0.1", 0))
server.listen(8)
(home / "control.json").write_text(
    json.dumps({"host": "127.0.0.1", "port": server.getsockname()[1]}), encoding="utf-8"
)
(home / "gateway.pid").write_text(
    json.dumps({"pid": pid, "create_time": start}), encoding="utf-8"
)

def handle(conn):
    try:
        data = b""
        while not data.endswith(b"\n"):
            chunk = conn.recv(65536)
            if not chunk:
                break
            data += chunk
        request = json.loads(data or b"{}")
        if request.get("op") == "identify":
            answer = {
                "home": identity_home,
                "pid": pid,
                "start_time": start,
                "served_profiles": served,
                "supervisor": "manual",
            }
            conn.sendall((json.dumps(answer) + "\n").encode("utf-8"))
        elif request.get("op") == "drain":
            (home / "drain-requested").write_text("yes", encoding="utf-8")
            conn.sendall(
                (json.dumps({"pid": request.get("pid"), "pausing": True}) + "\n").encode("utf-8")
            )
            if mode == "exit":
                server.close()
                (home / "control.json").unlink(missing_ok=True)
                (home / "gateway.pid").unlink(missing_ok=True)
                os._exit(0)
    finally:
        try:
            conn.close()
        except OSError:
            pass

while True:
    connection, _address = server.accept()
    handle(connection)
'''


def _spawn_gateway(home: Path, mode: str) -> subprocess.Popen[bytes]:
    home.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [sys.executable, "-c", _SERVER, str(home), mode],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if (home / "control.json").is_file():
            return proc
        if proc.poll() is not None:
            stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
            raise AssertionError(f"gateway exited before it was ready: {stderr}")
        time.sleep(0.01)
    proc.kill()
    raise AssertionError("gateway did not become ready")


def _stop(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=30)
    if proc.stderr is not None:
        proc.stderr.close()


def _pid_record(home: Path) -> tuple[int, float]:
    document = json.loads((home / "gateway.pid").read_text(encoding="utf-8"))
    return int(document["pid"]), float(document["create_time"])


def _gate_names(decision) -> list[str]:
    return [gate.name for gate in decision.gates]


def test_healthy_gateway_drains_and_all_six_gates_pass(tmp_path):
    home = tmp_path / "home"
    gateway = _spawn_gateway(home, "exit")
    try:
        pid, _start = _pid_record(home)

        decision = check_holders(
            home, drain_timeout_seconds=10.0, poll_interval_seconds=0.02
        )

        assert decision.ok is True
        assert _gate_names(decision) == list(GATE_NAMES)
        assert all(gate.ok for gate in decision.gates)
        assert not psutil.pid_exists(pid)
        assert not (home / "control.json").exists()
        assert not (home / "gateway.pid").exists()
        assert (home / "drain-requested").is_file()
    finally:
        _stop(gateway)


def test_identity_mismatch_is_refused_before_the_drain_request(tmp_path):
    home = tmp_path / "home"
    gateway = _spawn_gateway(home, "identity-mismatch")
    try:
        assert identify_control_socket(home) is not None

        decision = check_holders(home, drain_timeout_seconds=0.3, poll_interval_seconds=0.02)

        identity = decision.gate("1-control-identity")
        assert identity is not None and identity.ok is False
        assert decision.ok is False
        assert not (home / "drain-requested").exists()
    finally:
        _stop(gateway)


def test_supervisor_marker_refuses_without_draining(tmp_path):
    home = tmp_path / "home"
    gateway = _spawn_gateway(home, "stay")
    try:
        (home / "supervisor.json").write_text('{"owner": "systemd"}', encoding="utf-8")

        decision = check_holders(home, drain_timeout_seconds=0.3, poll_interval_seconds=0.02)

        supervisor = decision.gate("2-supervisor")
        assert supervisor is not None and supervisor.ok is False
        assert "systemd" in supervisor.detail
        assert decision.ok is False
        assert not (home / "drain-requested").exists()
    finally:
        _stop(gateway)


def test_multi_profile_gateway_is_refused_before_draining(tmp_path):
    home = tmp_path / "home"
    gateway = _spawn_gateway(home, "multi")
    try:
        decision = check_holders(home, drain_timeout_seconds=0.3, poll_interval_seconds=0.02)

        scope = decision.gate("5-profile-scope")
        assert scope is not None and scope.ok is False
        assert "multiple profiles" in scope.detail
        assert decision.ok is False
        assert not (home / "drain-requested").exists()
    finally:
        _stop(gateway)


def test_drain_timeout_refuses_while_the_pid_survives(tmp_path):
    home = tmp_path / "home"
    gateway = _spawn_gateway(home, "stay")
    try:
        started = time.monotonic()
        decision = check_holders(home, drain_timeout_seconds=0.3, poll_interval_seconds=0.02)
        elapsed = time.monotonic() - started

        assert decision.ok is False
        assert decision.gate("3-process-identity").ok is True
        drain = decision.gate("4-drain-confirmation")
        assert drain is not None and drain.ok is False
        assert "still holds the home" in drain.detail
        assert (home / "drain-requested").is_file()
        assert elapsed < 10.0
        assert psutil.pid_exists(gateway.pid)
    finally:
        _stop(gateway)


def test_pid_file_without_a_control_socket_is_refused(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "gateway.pid").write_text(str(os.getpid()), encoding="utf-8")

    decision = check_holders(home, drain_timeout_seconds=0.2, poll_interval_seconds=0.02)

    identity = decision.gate("1-control-identity")
    assert identity is not None and identity.ok is False
    assert "no control socket" in identity.detail
    assert decision.ok is False


def test_create_time_mismatch_is_refused_before_draining(tmp_path):
    home = tmp_path / "home"
    gateway = _spawn_gateway(home, "stay")
    try:
        pid, start = _pid_record(home)
        (home / "gateway.pid").write_text(
            json.dumps({"pid": pid, "create_time": start - 5000.0}), encoding="utf-8"
        )

        decision = check_holders(home, drain_timeout_seconds=0.3, poll_interval_seconds=0.02)

        process = decision.gate("3-process-identity")
        assert process is not None and process.ok is False
        assert "reused" in process.detail or "create time" in process.detail
        assert decision.ok is False
        assert not (home / "drain-requested").exists()
    finally:
        _stop(gateway)


def test_running_backend_in_the_spawn_ledger_refuses(tmp_path):
    home = tmp_path / "home"
    gateway = _spawn_gateway(home, "exit")
    backend = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        ledger = {
            "entries": [
                {
                    "pid": backend.pid,
                    "purpose": "dashboard",
                    "create_time": process_create_time(backend.pid),
                    "home": str(home),
                }
            ]
        }
        (home / "spawn-ledger.json").write_text(json.dumps(ledger), encoding="utf-8")

        decision = check_holders(home, drain_timeout_seconds=10.0, poll_interval_seconds=0.02)

        ledger_gate = decision.gate("6-spawn-ledger")
        assert ledger_gate is not None and ledger_gate.ok is False
        assert str(backend.pid) in ledger_gate.detail
        assert decision.ok is False
        # The gateway itself did drain; only the backend keeps the home.
        assert decision.gate("4-drain-confirmation").ok is True
    finally:
        backend.kill()
        backend.wait(timeout=30)
        _stop(gateway)


def test_empty_home_has_no_holders(tmp_path):
    home = tmp_path / "empty"
    home.mkdir()

    decision = check_holders(home, drain_timeout_seconds=0.2, poll_interval_seconds=0.02)

    assert decision.ok is True
    assert len(decision.gates) == len(GATE_NAMES)
    assert all(gate.ok for gate in decision.gates)
