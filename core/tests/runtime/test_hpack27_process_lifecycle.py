"""HPACK-27: real process lifecycle behind a fake llama.cpp server.

A genuine Python child (``fake_llama_server.py``) speaks the minimal llama-server
HTTP surface (/health, /v1/models, /props, /v1/chat/completions, /models/load,
/models/unload) and is spawned as a real OS process; the validated binary path is
redirected to ``[sys.executable, "-I", script, ...]`` by an injected
:class:`ProcessRunner`. No mocks, no sleep-polling in the test body: readiness is
the adapter's bounded probe and process waits are ``wait``/``poll``.
"""
from __future__ import annotations

import json
import shutil
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from atlas.engine.local_runtime.data_root import LocalRuntimePaths
from atlas.engine.local_runtime.processes import ProcessRunner
from atlas.engine.local_runtime_adapter import (
    ConflictError,
    LocalRuntimeAdapter,
    LocalRuntimeError,
)

pytestmark = pytest.mark.unit

FAKE_SERVER = r'''
import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    model_path = ""

    def log_message(self, *args):
        pass

    def _json(self, code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            return self._json(200, {"status": "ok"})
        if path == "/v1/models":
            return self._json(200, {"object": "list", "data": [{"id": "fake", "object": "model"}]})
        if path == "/models":
            return self._json(
                200, {"object": "list", "data": [{"id": "fake", "status": {"value": "loaded"}}]})
        if path == "/props":
            return self._json(200, {"build_info": "b-fake", "model_path": self.model_path})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            json.loads(raw or b"{}")
        except ValueError:
            pass
        if path == "/v1/chat/completions":
            print("COMPLETION", flush=True)
            return self._json(
                200, {"choices": [{"message": {"role": "assistant", "content": "paris"}}]})
        if path == "/models/load":
            print("LOAD", flush=True)
            return self._json(200, {"ok": True})
        if path == "/models/unload":
            print("UNLOAD", flush=True)
            return self._json(200, {"ok": True})
        return self._json(404, {"error": "not found"})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--ctx-size", default="8192")
    args = parser.parse_args()
    Handler.model_path = args.model
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print("READY", flush=True)
    server.serve_forever()


main()
'''

FAIL_SCRIPT = "import sys\nprint('boom', file=sys.stderr)\nsys.exit(3)\n"


class ScriptRunner(ProcessRunner):
    """Runs the validated fake binary slot as a real Python script."""

    def __init__(self, script: Path, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.script = Path(script)

    def spawn(self, argv, *, env=None, cwd=None, log_path=None):
        command = [sys.executable, "-I", str(self.script), *[str(item) for item in argv[1:]]]
        return super().spawn(command, env=env, cwd=cwd, log_path=log_path)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _write_gguf(path: Path) -> Path:
    path.write_bytes(b"GGUF" + (3).to_bytes(4, "little") + b"\x00" * 2048)
    return path


def _real_binary(tmp_path: Path) -> Path:
    binary = tmp_path / "llama-server.exe"
    shutil.copyfile(sys.executable, binary)
    return binary


@pytest.fixture()
def script_path(tmp_path: Path) -> Path:
    path = tmp_path / "fake_llama_server.py"
    path.write_text(FAKE_SERVER, encoding="utf-8")
    return path


def _adapter(tmp_path: Path, runner: ProcessRunner, *, port: int,
             deadline: float = 5.0) -> LocalRuntimeAdapter:
    binary = _real_binary(tmp_path)
    model = _write_gguf(tmp_path / "model.gguf")
    config = {
        "binary_path": str(binary),
        "model_path": str(model),
        "port": port,
        "readiness_deadline_s": deadline,
        "stop_grace_s": 3.0,
    }
    return LocalRuntimeAdapter(
        config,
        data_root=tmp_path / "data",
        process_runner=runner,
        settings_path=tmp_path / "user-settings.json",
    )


def _status_text(status: dict) -> str:
    return json.dumps(status, ensure_ascii=False)


def test_full_lifecycle_start_touch_stop_no_secret_leak(tmp_path: Path,
                                                        script_path: Path,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-secret")
    monkeypatch.setenv("ATLAS_FAKE_TOKEN", "tok-test-secret")
    port = _free_port()
    runner = ScriptRunner(script_path, tmp_path / "data")
    adapter = _adapter(tmp_path, runner, port=port)

    started = adapter.start_server()
    assert started["ok"] is True
    assert started["healthy"] is True
    assert started["base_url"] == f"http://127.0.0.1:{port}/v1"
    assert isinstance(started["pid"], int) and started["pid"] > 0
    assert started["already_running"] is False
    model_id = started["model_id"]
    assert model_id.startswith("llama-cpp:")

    status = adapter.status()
    assert status["supported"] is True
    assert status["backend"] == "llama.cpp"
    assert status["server"]["running"] is True
    assert status["server"]["managed"] is True
    assert status["server"]["healthy"] is True
    assert status["server"]["pid"] == started["pid"]
    assert status["models"][0]["id"] == model_id
    assert "local-runtime" in status["models_dir"]

    # Second start is idempotent and returns the same pid.
    again = adapter.start_server()
    assert again["already_running"] is True and again["pid"] == started["pid"]

    log_path = tmp_path / "data" / "local-runtime" / "logs" / "llama-server.log"
    assert log_path.is_file()
    assert "# spawn:" in log_path.read_text(encoding="utf-8", errors="replace")

    report = adapter.activate(model_id)
    assert report.ok is True
    assert report.server_ok is True and report.model_ready is True
    assert report.tool_call_ok is True
    assert report.model_id == model_id
    assert report.base_url == started["base_url"]
    assert report.detail["identity"]["model_id"] == model_id
    assert report.duration_ms >= 0
    assert log_path.read_text(encoding="utf-8", errors="replace").count("COMPLETION") == 1

    # A touch happens on every activation (liveness, not a cached flag).
    assert adapter.activate(model_id).ok is True
    assert log_path.read_text(encoding="utf-8", errors="replace").count("COMPLETION") == 2

    assert model_id in adapter.staged_model_ids()

    ejected = adapter.eject(model_id)
    assert ejected["ok"] is True and ejected["ejected"] is True
    assert log_path.read_text(encoding="utf-8", errors="replace").count("UNLOAD") == 1

    diag = adapter.diagnostics()
    assert diag["supported"] is True
    assert diag["job"] is None
    assert diag["paths"]["logs"].endswith("local-runtime\\logs") or \
        diag["paths"]["logs"].endswith("local-runtime/logs")

    stopped = adapter.stop_server()
    assert stopped["ok"] is True and stopped["stopped"] is True
    assert stopped["supported"] is True
    assert stopped["server"]["running"] is False
    assert stopped["server"]["managed"] is False

    idle = adapter.stop_server()
    assert idle["ok"] is True and idle["stopped"] is False
    assert adapter.status()["server"]["running"] is False

    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    for secret in ("sk-test-secret", "tok-test-secret"):
        assert secret not in log_text
        assert secret not in _status_text(status)
        assert secret not in _status_text(adapter.diagnostics())
        assert secret not in _status_text(report.to_dict())


def test_process_exits_before_ready_maps_to_502(tmp_path: Path) -> None:
    fail_script = tmp_path / "fail_llama_server.py"
    fail_script.write_text(FAIL_SCRIPT, encoding="utf-8")
    runner = ScriptRunner(fail_script, tmp_path / "data")
    adapter = _adapter(tmp_path, runner, port=_free_port(), deadline=3.0)

    with pytest.raises(LocalRuntimeError) as info:
        adapter.start_server()
    assert info.value.status_code == 502
    assert "exit code 3" in str(info.value)

    status = adapter.status()
    assert status["server"]["running"] is False
    assert status["server"]["managed"] is False
    assert "pid" not in status["server"]
    assert status["supported"] is True  # configuration itself is valid


class _OccupiedHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"status": "ok"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_port_occupied_by_external_server_is_409_and_untouched(tmp_path: Path,
                                                               script_path: Path) -> None:
    external = ThreadingHTTPServer(("127.0.0.1", 0), _OccupiedHandler)
    thread = threading.Thread(target=external.serve_forever, daemon=True)
    thread.start()
    port = external.server_address[1]
    try:
        runner = ScriptRunner(script_path, tmp_path / "data")
        adapter = _adapter(tmp_path, runner, port=port, deadline=2.0)

        with pytest.raises(ConflictError) as info:
            adapter.start_server()
        assert info.value.status_code == 409
        assert str(port) in str(info.value)

        # The external server was never touched and still answers.
        response = httpx.get(f"http://127.0.0.1:{port}/health", timeout=2.0,
                             trust_env=False, follow_redirects=False)
        assert response.status_code == 200

        with pytest.raises(ConflictError) as stop_info:
            adapter.stop_server()
        assert stop_info.value.status_code == 409
        assert httpx.get(f"http://127.0.0.1:{port}/health", timeout=2.0,
                         trust_env=False, follow_redirects=False).status_code == 200
    finally:
        external.shutdown()
        external.server_close()
        thread.join(timeout=5)


def test_restart_preserves_model_identity(tmp_path: Path, script_path: Path) -> None:
    runner = ScriptRunner(script_path, tmp_path / "data")
    adapter = _adapter(tmp_path, runner, port=_free_port())
    first = adapter.start_server()
    first_id = first["model_id"]
    assert adapter.stop_server()["stopped"] is True

    second = adapter.start_server()
    assert second["model_id"] == first_id
    assert adapter.status()["models"][0]["id"] == first_id
    assert adapter.stop_server()["stopped"] is True


def test_spawn_log_masks_secret_argv(tmp_path: Path) -> None:
    log_path = tmp_path / "masked.log"
    runner = ProcessRunner()
    process = runner.spawn(
        [sys.executable, "-I", "-c", "pass",
         "--api-key", "sk-test-secret", "--token=sk-other-secret"],
        log_path=log_path,
    )
    process.wait(timeout=20)
    process.stop(grace_s=2.0)
    text = log_path.read_text(encoding="utf-8", errors="replace")
    assert "sk-test-secret" not in text
    assert "sk-other-secret" not in text
    assert "'--api-key', '***'" in text
    assert "'--token=***'" in text


def test_child_env_is_isolated_and_credential_free(tmp_path: Path) -> None:
    paths = LocalRuntimePaths.resolve(tmp_path / "data")
    env = paths.child_env({
        "PATH": "C:/bin",
        "HOME": str(tmp_path / "home"),
        "USERPROFILE": str(tmp_path / "home"),
        "OPENAI_API_KEY": "sk-test-secret",
        "SOME_TOKEN": "tok-test-secret",
        "NORMAL_SETTING": "kept",
    })
    assert env["PATH"] == "C:/bin"
    assert env["HOME"] == str(tmp_path / "home")
    assert env["USERPROFILE"] == str(tmp_path / "home")
    assert env["NORMAL_SETTING"] == "kept"
    assert "OPENAI_API_KEY" not in env
    assert "SOME_TOKEN" not in env
    for key in ("TEMP", "TMP", "TMPDIR"):
        assert Path(env[key]) == paths.run
    assert Path(env["LLAMA_CACHE"]) == paths.cache
    assert Path(env["TEMP"]).resolve().is_relative_to(paths.base)
