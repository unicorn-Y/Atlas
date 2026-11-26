"""HPACK-27: the four llama endpoints through a real adapter and a fake server.

A bare FastAPI app mounts only ``local_models_router``; ``set_adapter`` injects a
real :class:`LocalRuntimeAdapter` whose process slot runs ``fake_llama_server.py``
as a real child. The app carries a real :class:`AppServices` container with a
small recording model manager (not a Mock), so ``/activate`` registration is
asserted on actual entries. Runtime artifacts and settings live in tmp paths.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import atlas.api.local_models_router as router_module
from atlas.api.app_services import AppServices
from atlas.engine.local_runtime.processes import ProcessRunner
from atlas.engine.local_runtime_adapter import LocalRuntimeAdapter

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
            return self._json(200, {"object": "list", "data": [{"id": "fake"}]})
        if path == "/props":
            return self._json(200, {"build_info": "b-fake", "model_path": self.model_path})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length) if length else b""
        if path == "/v1/chat/completions":
            return self._json(
                200, {"choices": [{"message": {"role": "assistant", "content": "paris"}}]})
        if path in {"/models/load", "/models/unload"}:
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
    server.serve_forever()


main()
'''


class FakeModelManager:
    """Real recording object implementing the model-manager seam used by the router."""

    def __init__(self) -> None:
        self.models: list[dict] = []

    def list_models(self) -> list[dict]:
        return [dict(item) for item in self.models]

    def add_model(self, entry: dict) -> None:
        self.models.append(dict(entry))

    def update_model(self, model_id: str, update: dict) -> None:
        for item in self.models:
            if item.get("id") == model_id:
                item.update(update)


class ScriptRunner(ProcessRunner):
    def __init__(self, script: Path):
        super().__init__()
        self.script = Path(script)

    def spawn(self, argv, *, env=None, cwd=None, log_path=None):
        command = [sys.executable, "-I", str(self.script), *[str(item) for item in argv[1:]]]
        return super().spawn(command, env=env, cwd=cwd, log_path=log_path)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _make_gguf(path: Path, marker: int = 0x11) -> Path:
    path.write_bytes(b"GGUF" + (3).to_bytes(4, "little") + bytes([marker]) * 4096)
    return path


def _real_binary(tmp_path: Path) -> Path:
    binary = tmp_path / "llama-server.exe"
    shutil.copyfile(sys.executable, binary)
    return binary


class Harness:
    def __init__(self, tmp_path: Path):
        self.tmp_path = tmp_path
        self.script = tmp_path / "fake_llama_server.py"
        self.script.write_text(FAKE_SERVER, encoding="utf-8")
        self.binary = _real_binary(tmp_path)
        self.model = _make_gguf(tmp_path / "qwen-test.gguf")
        self.port = _free_port()
        self.settings_path = tmp_path / "user-settings.json"
        self.adapter = LocalRuntimeAdapter(
            {"readiness_deadline_s": 5.0},
            data_root=tmp_path / "data",
            process_runner=ScriptRunner(self.script),
            settings_path=self.settings_path,
        )
        self.manager = FakeModelManager()
        services = AppServices(model_mgr=self.manager)
        app = FastAPI()
        app.include_router(router_module.router)
        app.state.services = services
        self.app = app
        self.client = TestClient(app)
        self.headers = {
            "X-Atlas-Api-Token": os.environ.get("ATLAS_API_TOKEN", ""),
            "Origin": "http://127.0.0.1:5173",
        }


@pytest.fixture()
def harness(tmp_path: Path):
    router_module.set_adapter(LocalRuntimeAdapter())
    built = Harness(tmp_path)
    router_module.set_adapter(built.adapter)
    yield built
    try:
        built.adapter.stop_server()
    except Exception:  # noqa: BLE001, S110 - teardown must not mask the test result
        pass
    router_module.set_adapter(LocalRuntimeAdapter())


def _configure(harness: Harness) -> dict:
    response = harness.client.put(
        "/api/local/models/llama/config",
        json={
            "binary_path": str(harness.binary),
            "model_path": str(harness.model),
            "port": harness.port,
        },
        headers=harness.headers,
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_config_endpoint_validates_and_persists(harness: Harness) -> None:
    missing = harness.client.put(
        "/api/local/models/llama/config",
        json={"binary_path": str(harness.tmp_path / "missing.exe")},
        headers=harness.headers,
    )
    assert missing.status_code == 422
    assert "不存在" in missing.json()["detail"]

    text_binary = harness.tmp_path / "text-server.exe"
    text_binary.write_text("not an executable", encoding="utf-8")
    rejected = harness.client.put(
        "/api/local/models/llama/config",
        json={"binary_path": str(text_binary)},
        headers=harness.headers,
    )
    assert rejected.status_code == 422

    bad_model = harness.tmp_path / "model.bin"
    bad_model.write_bytes(b"GGUF" + (3).to_bytes(4, "little") + b"\x00" * 32)
    rejected_model = harness.client.put(
        "/api/local/models/llama/config",
        json={"model_path": str(bad_model)},
        headers=harness.headers,
    )
    assert rejected_model.status_code == 422

    rejected_port = harness.client.put(
        "/api/local/models/llama/config",
        json={"port": 70000},
        headers=harness.headers,
    )
    assert rejected_port.status_code == 422

    status = _configure(harness)
    assert status["supported"] is True
    assert status["backend"] == "llama.cpp"
    assert status["server"]["running"] is False
    assert status["models"][0]["id"].startswith("llama-cpp:")
    assert "local-runtime" in status["models_dir"]

    settings = json.loads(harness.settings_path.read_text(encoding="utf-8"))
    assert settings["llama_cpp"]["port"] == harness.port
    assert settings["llama_cpp"]["binary_path"] == str(harness.binary.resolve())


def test_start_activate_stop_flow(harness: Harness) -> None:
    status = _configure(harness)
    model_id = status["models"][0]["id"]

    started = harness.client.post("/api/local/models/llama/start", headers=harness.headers)
    assert started.status_code == 200, started.text
    started_body = started.json()
    assert started_body["ok"] is True and started_body["healthy"] is True
    assert started_body["model_id"] == model_id
    assert started_body["base_url"].endswith("/v1")
    # Legacy flat status shape the settings panel reads.
    assert started_body["port"] == harness.port
    assert started_body["running"] is True
    assert started_body["binary_path"] == str(harness.binary.resolve())

    again = harness.client.post("/api/local/models/llama/start", headers=harness.headers)
    assert again.status_code == 200
    assert again.json()["already_running"] is True
    assert again.json()["pid"] == started_body["pid"]

    live = harness.client.get("/api/local/models/llama/status", headers=harness.headers).json()
    assert live["supported"] is True
    assert live["server"]["running"] is True
    assert live["server"]["managed"] is True

    activated = harness.client.post(
        "/api/local/models/llama/activate",
        json={"model_id": model_id},
        headers=harness.headers,
    )
    assert activated.status_code == 200, activated.text
    body = activated.json()
    assert body == {"id": model_id, "added": True, "name": harness.model.stem}
    assert len(harness.manager.models) == 1
    entry = harness.manager.models[0]
    assert entry["provider"] == "llama-cpp"
    assert entry["local_only"] is True
    assert entry["base_url"] == started_body["base_url"]
    assert entry["litellm_model"] == f"llama-cpp/{harness.model.stem}"

    second = harness.client.post(
        "/api/local/models/llama/activate",
        json={"model_id": model_id},
        headers=harness.headers,
    )
    assert second.status_code == 200
    assert second.json()["added"] is False
    assert len(harness.manager.models) == 1

    # The settings panel activates with an empty body: configured model is used.
    panel_style = harness.client.post(
        "/api/local/models/llama/activate",
        json={},
        headers=harness.headers,
    )
    assert panel_style.status_code == 200, panel_style.text
    assert panel_style.json()["id"] == model_id
    assert panel_style.json()["added"] is False

    missing = harness.client.post(
        "/api/local/models/llama/activate",
        json={"model_id": "llama-cpp:ghost-00000000"},
        headers=harness.headers,
    )
    assert missing.status_code == 404

    stopped = harness.client.post("/api/local/models/llama/stop", headers=harness.headers)
    assert stopped.status_code == 200, stopped.text
    stopped_body = stopped.json()
    assert stopped_body["ok"] is True
    assert stopped_body["stopped"] is True
    assert stopped_body["supported"] is True
    assert stopped_body["server"]["running"] is False

    after = harness.client.get("/api/local/models/llama/status", headers=harness.headers).json()
    assert after["server"]["managed"] is False


def test_activate_before_start_is_409(harness: Harness) -> None:
    status = _configure(harness)
    model_id = status["models"][0]["id"]
    response = harness.client.post(
        "/api/local/models/llama/activate",
        json={"model_id": model_id},
        headers=harness.headers,
    )
    assert response.status_code == 409
    assert "启动" in response.json()["detail"]


def test_start_without_configuration_is_422(harness: Harness) -> None:
    response = harness.client.post("/api/local/models/llama/start", headers=harness.headers)
    assert response.status_code == 422
    assert "配置" in response.json()["detail"]


def test_llama_status_origin_guard(harness: Harness) -> None:
    evil = harness.client.get(
        "/api/local/models/llama/status",
        headers={"Origin": "https://evil.example"},
    )
    assert evil.status_code == 403
